# Architecture

The LLM proposes mappings and writes complete Python pipelines. The application
owns approval, orchestration, validation and audit records—not a transformation
DSL or code compiler. Generated pipelines run only in a separate worker container.

## System overview

```mermaid
flowchart TB
    User["User / browser / CLI"]

    subgraph Application["Trusted application service · FastAPI"]
        Routes["Web UI and JSON API<br/>Authentication and client access checks"]
        Workflow["Upload, mapping review and result approval<br/>workflow.py"]
        Parse["Parse files and profile tables<br/>parser.py"]
        Mapping["Retrieve evidence and propose mappings<br/>mapping.py"]
        Generation["LLM script generation and syntax checks<br/>codegen.py"]
        Candidates["Bounded candidate loop and publication<br/>adaptive_pipeline.py"]
        Validation["Output checks and audit records<br/>pipeline.py"]
    end

    DB[("PostgreSQL + pgvector<br/>Catalogs, evidence, mappings,<br/>candidates, runs and lineage")]
    Blobs[("Blob storage · GCS or local adapter<br/>Raw files, scripts, snapshots,<br/>CSV outputs and logs")]
    Model["Organization-configured<br/>OpenAI-compatible LLM provider"]

    subgraph Isolation["Separate disposable worker container"]
        Worker["Execution API<br/>sandbox_worker.py"]
        Process["Model-authored Python / Polars<br/>Bounded inputs, time and output size"]
        Worker --> Process
    end

    User --> Routes
    Routes --> Workflow
    Routes --> Candidates
    Workflow --> Parse
    Parse --> DB
    Workflow --> Blobs
    Workflow --> Mapping
    Mapping <--> DB
    Mapping <--> Model
    Workflow --> DB
    Candidates --> Generation
    Generation <--> Model
    Candidates <--> DB
    Candidates <--> Blobs
    Candidates -->|"Authenticated request: script, mapping, source bytes"| Worker
    Worker -->|"CSV bytes or execution failure"| Candidates
    Candidates --> Validation
    Validation --> DB
```

The worker receives copied source bytes, not storage or database credentials.
The application reads and writes durable storage on its behalf.

## Mapping-to-output flow

```mermaid
sequenceDiagram
    actor User
    participant App as Application
    participant LLM as LLM provider
    participant Store as Blob storage
    participant Worker as Isolated worker
    participant DB as PostgreSQL

    User->>App: Upload source files and target schema
    App->>Store: Retain immutable raw files
    App->>DB: Store profiles, catalogs and extracted evidence
    App->>LLM: Request mapping proposal with schema and relevant evidence
    LLM-->>App: Proposed mappings and transformation intent
    App->>DB: Save versioned mapping
    App-->>User: Review mappings and request changes
    User->>App: Approve mapping and run
    App->>DB: Record mapping approval
    App->>Store: Read and hash bounded source snapshots

    loop At most three candidate attempts; stop on first passing candidate
        App->>LLM: Mapping, schema, previous script and sanitized failure feedback
        LLM-->>App: Complete Python script
        App->>App: Check script size and Python syntax
        opt Script passes pre-execution checks
            App->>Store: Retain candidate script
            App->>Worker: Script, mapping metadata and source snapshots
            Worker->>Worker: Execute once with resource limits
            Worker-->>App: CSV outputs or execution failure
            Note over Worker: Container exits after execution response
            App->>App: Check output tables, columns and validation rules
        end
        App->>DB: Record candidate status and diagnostics
    end

    opt A candidate passes validation
        App->>Store: Retain outputs and complete source snapshots
        App->>DB: Retain source, script, mapping and output hashes
        App->>App: Reverify retained hashes before publication
        App->>Store: Publish exact candidate code, mapping and CSV outputs
        App->>DB: Record execution, validation, lineage and publishing identity
        App-->>User: Display results for review
        User->>App: Approve or reject results
        App->>DB: Record result decision
    end
```

## Boundaries and guarantees

- **Permissions:** there are two application roles: admin and user. Only admins
  manage users, invitations, roles, and memberships. Organization members can
  perform the full mapping/execution/review workflow and configure their provider.
  Membership still scopes tenant data; a legacy organization-admin membership
  does not grant platform-administration powers. Existing stored `platform_admin`
  values remain compatible; no organization administrator is promoted globally.
- **Mapping versions:** approval freezes a mapping's contents. Create a draft
  revision with `POST /mapping-specs/{id}/revisions`, the mapping page's
  **Create draft revision** action, or `pop revise mapping.json --output draft.json`.
  Revisions retain ancestry, copy columns to new IDs, and require fresh approval.
  Family version allocation and mapping edits/approval use row locks.
- **Result lifecycle:** execution progresses from pending/running to success or
  failure independently of human review (`pending`, `approved`, `rejected`). Only
  successful runs can be reviewed. Decisions retain reviewer identity, time and
  reason without altering execution completion time. Repeated identical decisions
  are idempotent; conflicting decisions require a new revision/run. Use the result
  page, execution-run API, or `pop review RUN_ID [--reject --reason TEXT]`.
  Legacy run statuses/logs are retained; migration cannot infer past approvals or
  distinguish old technical failures from business rejections.
- **Model responsibility:** interpret transformation intent and generate the entire
  script. Mapping expressions are suggestions, not executable templates.
- **Application responsibility:** enforce access and approval gates, check syntax
  and size, validate returned outputs, retain artifacts and publish verified results.
  Syntax checks do not execute the script or establish semantic correctness.
- **Worker boundary:** no inherited application secrets or direct database/blob
  access. Deployment must deny outbound traffic, use an unprivileged service
  account and avoid reusing containers after execution. Python resource limits
  alone are not a security sandbox.
- **Model feedback:** retries receive previous code, worker locations and the
  complete worker error/traceback with credentials redacted, not a generic error
  category. Source files are not attached, but errors can contain source values
  rendered by libraries. Initial mapping proposals can include retrieved
  source evidence; that is a separate provider interaction.
- **Review:** the normal run action publishes the first validated candidate under
  the mapping approver's identity. Explicit candidate-review endpoints also exist;
  a separate code-review screen is not mandatory. Result approval remains separate.
- **Reproducibility:** retain the exact generated code and input/output hashes;
  do not regenerate code when publishing. Publication checkpoints support recovery
  after interrupted requests.

## OpenCode generation and human result review

With `PIPELINE_GENERATOR=opencode`, `agent_runner.py` calls the existing one-shot
worker running `agent_worker.py` for a provider preflight and one harness run per
application attempt. That worker has shell access and model-provider egress, but
must have no application credentials or other tenants' files. It explicitly
registers the configured provider/model and receives one organization model key.
Source values may be sent to that provider during inspection.

There is no verification service or application-side rerun. OpenCode executes and
tests its code; generated artifacts and the agent report go to the existing human
result-review flow. Execution success is not correctness approval. The API checks
artifact transport/integrity, not schema or business correctness. Terraform reuses
the worker resource with the shared image, provider egress and a longer timeout.
Internal repairs belong to OpenCode, not an outer application repair loop. See
[worker setup and human review](agent-runner.md). The earlier diagrams describe
the legacy implementation retained during migration.

## Code map

Uploads (API, browser, local folders and Drive snapshots) use
`services/ingestion.py` for quotas, MIME detection and raw-file registration.
JSON patches and guided browser edits use `services/mappings.py` for the same
catalog/type validation. Repositories flush within caller-owned transactions;
`database.py` constructs connections without importing business operations.

This is an incremental extraction: legacy query/admin handlers and other workflow
operations still contain SQL. `tests/test_architecture.py` explicitly allowlists
those handlers and prevents new HTTP database access or repository commits. Remove
entries as those handlers migrate; do not expand the list for new features.

| Area | Main files |
| --- | --- |
| Application composition | `backend/src/app.py` |
| HTTP adapters | `backend/src/routers/web.py`, `backend/src/routers/auth.py`, `backend/src/routers/api.py` |
| Shared upload and edit services | `backend/src/services/ingestion.py`, `backend/src/services/mappings.py` |
| Connection construction and persistence | `backend/src/database.py`, `backend/src/repositories/` |
| Workflow and mapping representation | `backend/src/workflow.py`, `backend/src/mapping_specs.py` |
| Ingestion and evidence | `backend/src/parser.py`, `backend/src/db_ops.py` |
| Mapping proposals | `backend/src/mapping.py` |
| Complete-script generation | `backend/src/codegen.py` |
| OpenCode worker and human review | `backend/src/agent_runner.py`, `backend/src/agent_worker.py`, `Dockerfile` |
| Candidate retries and publication | `backend/src/adaptive_pipeline.py` |
| Container execution | `backend/src/sandbox_worker.py` |
| Validation and execution records | `backend/src/pipeline.py` |
| Storage adapters | `backend/src/artifact_store.py`, `backend/src/dependencies.py` |
| Persistence models | `backend/src/models.py` |
