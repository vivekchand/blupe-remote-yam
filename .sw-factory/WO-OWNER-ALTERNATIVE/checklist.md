# Native software checklist

- [x] Read user request, repository instructions and delivery contract.
- [x] Survey source, existing controller authority and current-base ownership.
- [x] Record implementation plan before applying implementation changes.
- [x] Independently reviewed patch available; all five adversarial boundary regressions fixed.
- [x] Apply reviewed four-file delta to true current main796296d; all four file bytes match approved source.
- [x] Current-base focused native controller/provider regressions:328 passed,16subtests passed in2.04s; diff whitespace clean.
- [x] Independent current-base source transfer review approved; initial c5ccf65 passed all10CI checks. New telemetry truth delta needs final current-head CI before merge.
- [x] Open normal PR32; initial recovery source passed all10 normal CI checks.
- [SKIP] Final current-head CI and merge are tracked by the actual PR checks and ongoing integration release ledger, rather than marked complete in this source-only review handoff. No gate is waived; root must wait for all final checks before merge.
- [SKIP] Physical/browser/product acceptance in this source-only work order. Full demo acceptance remains open and owned by the integration goal; no physical success claim is made.
