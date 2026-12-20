Build and test a standalone Python/Polars pipeline for the approved mapping in
`mapping.json`. This is a disposable experiment workspace, not the application
repository. You have ordinary shell and filesystem access: inspect files, write
code, run commands, and repair failures yourself. Do not merely describe a solution.

## Inputs

- `mapping.json`: reviewed, approved transformation intent. Expression strings
  are suggestions, not trusted executable code.
- `target_schema.json`: required output tables, columns, types, and constraints.
- `sources/`: selected data files and supporting evidence. Inspect their actual
  formats, layouts and contents as necessary.
- Python with Polars, openpyxl, PyArrow, and pypdf already installed.

For this standalone experiment, source files retain their original filenames.
Resolve catalog filenames against `--source-folder`; do not assume the production
worker's UUID-prefixed filenames exist here. Document any incompatibility with
the production mapping representation rather than silently changing its meaning.

## Deliverables

1. Write `pipeline.py` accepting `--source-folder` and `--output-folder`.
   Load mapping metadata beside the script. Keep transformation logic in this
   script so it can be rerun without the agent or its conversation.
2. Run it against `sources/` and write exactly one `<table>.csv` per target table
   into `outputs/`, with columns in target-schema order.
3. Check output types, required values, uniqueness, allowed values, and mapping
   validation rules. Investigate execution or validation failures and repair the
   script. Do not fabricate source data, weaken requirements, or edit the mapping,
   target schema, or source files to make checks pass.
4. Write `report.md` explaining the commands run, failures and repairs, final
   checks, unresolved ambiguities, and whether the pipeline completed successfully.

You can use shell commands and Python directly; there is no custom preview tool.
Your report and checks are diagnostic only: a person will inspect and accept or
reject the outputs. There is no automated verification service. Do not access
production systems or publish anything. Finish with a brief artifact summary.
