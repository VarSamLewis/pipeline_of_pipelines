# Pipeline of Pipelines

**Build and execute ETL pipelines dynamically from source files, a target schema,
and supporting business context.** Instead of hand-writing a new integration for
every dataset, the application uses an LLM to propose source-to-target mappings,
generate transformation code, and repair that code using execution errors and
validation feedback.

Raw files are stored on upload, before mapping or execution. Spreadsheets and
other tabular sources supply the data; PDFs, emails, and text documents can supply
the evidence and business rules needed to interpret it. The same uploaded sources
can feed multiple mappings and target datasets.

## How it works

1. **Store and understand the inputs.** Retain original files, discover source
   tables and columns, profile their contents, and extract searchable evidence.
2. **Generate a mapping.** Combine source profiles, relevant evidence, and the
   requested target schema into a versioned source-to-target mapping.
3. **Review and approve.** Let a person inspect and edit the mapping before
   approving it for execution.
4. **Generate and run the pipeline.** OpenCode writes, executes and tests a complete
   Python/Polars script in the existing isolated worker, not the application process.
5. **Repair inside the harness.** OpenCode manages tools, model calls and repairs
   within a bounded run. The application does not wrap it in another repair loop.
6. **Retain and review the result.** Retain mappings, generated code, source
   snapshots, outputs, hashes, diagnostics and execution history. A person inspects
   the outputs and agent report, then accepts or rejects the result. There is no
   separate verification service or automatic correctness approval.

## What the project provides

- Heterogeneous file ingestion and evidence-backed mapping proposals.
- Human-reviewed, versioned mapping specifications.
- Dynamic code generation, execution, error reporting, and repair attempts.
- Human result verification informed by generated outputs, code and agent reports.
- Retained files and artifacts for review and reproducibility.
- Column-level lineage linking outputs to sources, evidence, mappings, and runs.
- A browser interface, JSON API, and development CLI.
- Downloadable Python pipelines, mapping JSON, and CSV outputs per target table.

The application owns the workflow, human approval gates, and audit trail.
The model proposes mappings and writes the transformation scripts; there is no
fixed transformation-plan compiler. Agent test success is not human approval of
the output or its business meaning.

## Current implementation

The current implementation uses Python, FastAPI, PostgreSQL with pgvector, blob
storage adapters, and Polars. Generated scripts run in a separate disposable
worker. It currently targets bounded file inputs rather than warehouse-scale
transformations.

## Documentation

- [Setup, configuration, running, API examples, CLI usage, and testing](docs/running.md)
- [Architecture and execution boundaries](docs/architecture.md)
- [OpenCode worker and human result review](docs/agent-runner.md)
- [CLI design](docs/cli.md)
- [Production runbook](docs/production_runbook.md)
- [Development test checklist](docs/development_test_checklist.md)

`examples/complex_client/` contains a multi-source fixture with a workbook,
supporting PDFs, emails, text documents, and a target schema for customers and
orders.
