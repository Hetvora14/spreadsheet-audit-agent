# An LLM Agent for Auditing Municipal Fee-Calculation Spreadsheets

Public portfolio edition of the Bachelor thesis of Het Yogeshbhai Vora
(Electrical Engineering and Information Technology, Hochschule
Ravensburg-Weingarten), written in cooperation with Heyder + Partner.


## Thesis and defence presentation

- [Bachelor thesis — public abridged PDF](docs/Bachelor_Thesis_Public_Abridged.pdf)
- [Defence presentation — public abridged PDF](docs/Thesis_Defence_Public_Abridged.pdf)

These public editions retain the methods, aggregate findings, limitations and
AI-use disclosure. They omit personal identifiers, detailed client case examples
and private run-record appendices. The thesis evaluation chapter is omitted;
its aggregate findings remain in the abstract and conclusion and in the defence
slides. Original page and slide numbers are retained, so gaps are intentional.
These are abridged portfolio copies, not the complete submitted documents.

## Research question

German municipalities set user fees from calculations that are usually kept in
Excel workbooks. Under the cost-recovery principle, the fee revenue generally may
not exceed the eligible costs of the service, so an error in the workbook can
invalidate the fee basis. These workbooks are checked by hand. Their layouts and
labels differ from one municipality to the next, so a reviewer has to understand
what each table is meant to calculate as well as check its arithmetic. A wrong
formula can still produce a plausible number, and recalculating that same
formula only shows that the stored value matches it.

The thesis asks how such a review can be supported by an agent that:

- works across workbooks and layouts without a checking procedure written for
  each one,
- tests what a value *should* be rather than only re-running its formula,
- separates a supported defect from a question the workbook cannot answer, and
- leaves every reported result traceable to the evidence behind it.

## Approach

The work divides interpretation from calculation:

- **The language model interprets.** It reads worksheet labels and structure,
  declares what each table appears to do, and proposes expressions to test.
- **Deterministic tools compute and decide.** They evaluate each proposed
  expression against the stored value (absolute tolerance EUR 0.10), check the
  agent's declarations against the workbook's formula references, trace whether
  a defect can reach a designated result, and compute the verdict from recorded
  evidence. The model can make the verdict stricter, never more reassuring.

Several safeguards come out of this division:

- **Plan-driven coverage.** Before checking a worksheet, the agent records a plan
  that assigns every formula cell to verification, representative sampling, or a
  justified exemption. A table cannot close until the plan is satisfied.
- **Self-confirmation guard.** A check that merely restates the target cell's
  own formula is marked as such and is not counted as independent evidence.
- **Warnings and contradictions.** Structural irregularities and conflicts
  between label-based and formula-based readings must be answered with a
  finding, an abstention, or a note.
- **Impact tracing and corrections.** A finding must be traced to the result it
  can affect. A proposed correction is recomputed, and the cells that directly
  use it are checked again.
- **Checked report claims.** Statements in the final report must be backed by
  recorded checks or findings.

A topic-neutral ontology (`ontology/core.ttl`; 81 classes, 30 object properties,
14 datatype properties) was developed from a corpus of 91 company workbooks. The
running agent does not load the ontology. Its prompt contains 21 roles selected
from it, plus five table patterns: register, rollforward, derivation chain,
allocation matrix, and summary link.

## Evaluation

The evaluation uses real Heyder + Partner workbooks and Mistral's hosted
`mistral-medium-2604` model. It covers:

- **Defect detection** on errors documented in original workbooks and on eleven
  changes planted in altered copies.
- **Design comparisons**, such as plan-driven versus per-cell checking and JSON
  versus XML worksheet input.
- **The ontology**: a three-arm prompt comparison, and competency-question
  grading of the table patterns the agent declared.
- **Behaviour, traceability, and cost** across twelve saved runs.

The agent reported clear spreadsheet faults such as broken references. Subtle
errors in otherwise plausible calculations were found less reliably: of the
eleven planted changes, two received precise findings and one more a qualified
table-report entry. The records show that the arithmetic of each check is
reproducible and that reported results can be traced back to it. They also show
that the agent does not consistently choose independent checks or turn warnings
into correct findings. The agent is therefore an inspectable aid to review, not
a replacement for it.

## Contribution and AI assistance

I defined the research problem, requirements, system architecture and evaluation
approach, and interpreted the results. Implementation code was generated with
substantial AI assistance and developed through iterative testing and feedback.
This repository is evidence of the research and system design; it should not be
read as a claim that I independently hand-coded every component.

## Public repository scope

This is a separate public code snapshot with fresh Git history, accompanied by abridged thesis PDFs. The complete
research repository remains private. Client workbooks, saved run archives,
worksheet dumps, corpus census records and saved evaluation results are excluded.
Private workbook examples embedded in prompts/comments have been generalized.

| Path | Contents |
| --- | --- |
| `structured_agent/` | Orchestration, deterministic tools, prompts, perception, dependency analysis and reports. |
| `ontology/core.ttl` | Topic-neutral ontology; `validate.py` checks syntax and references. |
| `ontology/regrounding/` | Corpus processing scripts; input data and generated census are private. |
| `ontology_eval/` | Competency-question grading code; requires separately supplied run records. |
| `examples/make_synthetic_workbook.py` | Generates a small invented workbook for an offline planning smoke check. |

The evaluation figures above summarize the thesis; their private supporting
records are not distributed here. Public code alone cannot reproduce those
experiments. The retained `live_acceptance.py` harness depends on a private
canonical fixture and is not a public test suite. No full LLM audit or deployment
validation is claimed for this public copy.

For review, start with `batched_orchestrator.py`, then `orchestrator.py`,
`agent_tools.py`, `run_state.py` and `report.py`. This is a research prototype:
model-driven semantic checking remains unreliable, and outputs need expert review.

## Running

Requires Python 3.11 or later.

```bash
pip install -r requirements.txt

# Preview how a workbook would be split into batches (no API calls)
python3 -m structured_agent.batched_orchestrator path/to/workbook.xlsx --plan-only

# Run an audit (needs MISTRAL_API_KEY in the environment or in structured_agent/.env)
python3 -m structured_agent.batched_orchestrator path/to/workbook.xlsx
```

Results are written to `structured_agent/runs/api_model/<workbook>__<timestamp>__batched/`.

Offline synthetic smoke check (no API key or client data):

```bash
python3 examples/make_synthetic_workbook.py /tmp/synthetic_audit.xlsx
python3 -m structured_agent.batched_orchestrator /tmp/synthetic_audit.xlsx --plan-only
```

This checks workbook loading and batch planning only. It does not demonstrate
semantic error detection. A real audit sends workbook-derived content to the
configured hosted model and may incur API costs; use only authorized input data.

To check the ontology file:

```bash
pip install -r ontology/requirements.txt
python3 ontology/validate.py
```
