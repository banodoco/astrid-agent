# R16 hosted update failure injection investigation

R16-Q-12 follow-up: `update_job.py:1484` explicitly reapplies `old.env` in
the native worker wrapper. A systemd/manager port-zero override therefore loses
to the installed R15 port, even if it reaches that process. `service-env.json`
does not admit a door-port setting (`service.py:41`). The alternatives below
remain historical designs, not established mechanisms.

The test-only `scripts/journey_update_fault.py` and
`scripts/journey_update_fault_connect.c` now prototype worker-cgroup-scoped native
connection refusal gated on the real journal's `switched` phase. Every connect
rereads that phase; `recovering` makes the fault inert before workspace restore,
without polling to remove a network rule. Offline tests cover its barrier and
cleanup; no hosted worker, health failure or rollback has been proved. This
prototype is not wired into the journey workflow.

The R14 rollback helper `scripts/journey_ur_stack.py:update_with_door_port` sets
`ASTRID_RUNTIME_DOOR_PORT=0` in the environment of its direct `public/install
--update` subprocess. `astrid/installer/backend.py` uses that variable when it
constructs a staged version's environment, and verifies the version using that
recorded port. This is evidence about the direct installer process only.

The hosted request launches a separate transient user unit through
`astrid/installer/update_job_platform.py:launch`. Its `systemd-run --user`
command explicitly sets HOME but does not pass the port variable. A variable in
the HTTP client's or installer subprocess's environment is therefore not proof
that the worker receives it. The systemd user manager has its own environment;
its contents on a hosted runner have not been measured here. Consequently this
injection is not established for the hosted path.

A possible test-only design is to run the journey under a disposable user and
user manager, arrange for only the named transient update worker to receive a
port-zero override, and prove the worker's effective environment and staged
version's port before allowing verification to proceed. Use a synchronization
barrier so the candidate-side save completes while its Runtime is live before
the controlled failure. Record the operation ID, worker unit and transaction;
then remove the override and verify the manager environment and service state
are restored in a `finally` cleanup, including on failure. Do not change the
shared manager environment without isolation: other units can inherit it and
there is a race with the Runtime service launch. Neither a targeted override nor
such a barrier is implemented or validated here. A hosted experiment must also
prove the exact failure was health verification and that rollback belongs to
the same operation, rather than treating an arbitrary worker failure as proof.

Another candidate design is a short-lived, uniquely named nftables rule on the
isolated runner that rejects loopback health traffic **only from the exact
transient worker cgroup**, leaving the Runtime service and harness outside that
cgroup so the candidate can start and the save can complete. Install the rule
before activation and remove it as soon as rollback begins, before the worker
verifies the restored Runtime; otherwise it would also break rollback health.
The harness would need a bounded watcher, independent cleanup on every exit,
proof of the cgroup and effective rule, evidence that the fault specifically
caused candidate verification to time out, and proof that the restored Runtime
and manager have no residual rule. A race between rule removal and rollback
verification must be eliminated, not assumed away. This is another design, not
an implemented or proven injection; nftables cgroup matching, subprocess
inheritance and hosted-runner support remain to be tested.
