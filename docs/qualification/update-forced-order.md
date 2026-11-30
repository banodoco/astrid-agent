# R16 forced update receipt order

The admitted R15 and the saved fixture form the baseline. The first Update now
is the forced-failure operation: while its worker is still verifying the
candidate, the harness observes the candidate, saves the project and captures
its projection. The same operation must then finish in product rollback. The
`update` and `failure` receipt stages therefore contain the same hosted record
and staged observation; they describe one operation, not two. A later normal
Update now is a distinct operation.

`baseline.project_revision` identifies the original R15 fixture. After the
forced rollback, `rollback.opened_revision` must identify the candidate-saved
revision, and the R15 projection must match the candidate projection subject to
the existing explicit exclusions. The old Runtime edit and final projection
remain required. The receipt order describes evidence and does not mean that
the harness waits for the forced update to finish before performing the save.

These checks alone do not prove a health failure was caused by the fault. The
worker traceback, native refusal witness, linked journal and worker receipts,
restored identities, and fault cleanup must also be checked before a hosted
qualification can pass.
