# Recovery across the consumer boundary

Status: current, introduced with 0.1.0a20.
This page is the failure-point matrix and the runbook for one job that crosses the boundary
between Capture and a host application: which step makes which state durable, who owns it, what
a crash at that point leaves, and how the job continues. It states what was exercised locally
and what was not. The lifecycle and the error codes are in the
[consumer contract](consumer-contract.md); journal and resume are specified in the
[architecture](architecture.md#run-journal-and-resume-s1b3).

The reference harness is [the neutral consumer](../examples/neutral_consumer.py). A recovery
exercise with Iceshelf on 2026-11-19 also covered a real local host job, lease fencing, and
the restoration of PostgreSQL and files.
See [Not exercised](#not-exercised) for target-host acceptance.

## What every recovery preserves

Whatever happened and however often the job is started again:

- The original is byte-identical, and Capture never wrote to it.
- Every source page is in the output or in an exclusion with a reason; a page used twice is an
  explicit copy with its own occurrence ID.
- A result exists only with `COMPLETE`, and the host accepts it only through `run_status`
  (`complete`) and the hashes in the receipt.
- The host's store holds exactly the document the receipt names, once, and exactly one
  acknowledgement names it.
- A killed or failed start reports no success.

## Transitions and their owners

A transition is durable when its marker is on disk. "Left by a crash" is the state when the
process dies before the marker.

| # | Transition | Owner | Durable marker | Left by a crash | Next start | Evidence |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Scanner delivery secured | Capture intake (`ingest`) | `intake-record/1` after the original under its hash | Staging temporaries; the source still in the spool | The next round cleans staging and secures the delivery again; an unacknowledged record with the same content is reused | `tests/test_ingest_recovery.py` (`ingest-after-original`, `ingest-after-record`) |
| 2 | Delivery acknowledged to the producer side | Capture intake | Source moved to `acknowledged/<id>`, then `intake-ack/1` | A record without an acknowledgement | The next round publishes the acknowledgement for a source that already moved, or moves it | `tests/test_ingest_recovery.py`, `tests/test_ingest_move.py` (`ingest-after-move`) |
| 3 | Intake consumed by the host | Host | The host's own job record | Nothing in Capture: an intake record does not know its consumers | Host-specific; the host reads `originals/` and `intakes/` and never writes there | Iceshelf synthetic job creation and Apply in the Iceshelf recovery exercise |
| 4 | Plan accepted | Host | The stored plan with its digest | No plan | Inspect and plan again; a stored plan is never replaced | `host:plan-stored` |
| 5 | Run reserved | Capture Apply | Run directory, then the journal's `started` record | A directory without a journal: status `blocked`, `journal_missing` | **No automatic recovery**: see [the reserved directory](#a-run-directory-without-a-journal) | `test_a_run_directory_reserved_before_its_first_record_stops_for_the_operator` |
| 6 | Outputs, `plan.json`, `features.json`, `manifest.json` | Capture Apply | Journal records `staged` and `published` per artifact | `<name>.tmp` leftovers and a partial set; status `resumable` | Apply with `resume`, by the installation that started the run; verified published files are kept | `capture:after-started`, `capture:after-published-result-1.pdf`, `capture:before-complete`; every boundary one by one in `tests/test_resume_faults.py` |
| 7 | Receipt | Capture Apply | `COMPLETE`, the only success boundary | No receipt, so no result | As 6. After `COMPLETE` the run is `complete` even if the journal's last record is missing | `capture:after-published-COMPLETE` |
| 8 | Document stored by the host | Host | The document under its hash in the host's store | A private file, complete or partial, or the stored document with the private file still beside it | Under the job's lease: remove the private file, verify the run, store again if the name is missing; an existing name is never replaced | `host:document-written`, `host:document-stored`, `disk-full-while-storing`, `permission-denied-while-storing` |
| 9 | Publication acknowledged by the host | Host | Acknowledgement naming plan digest, manifest hash, source hash, and documents | Stored documents without an acknowledgement; a `.spdf-*` file beside or instead of the record | Remove the `.spdf-*` file, publish again from the receipt; the store step is idempotent | `host:acknowledged`, `read-only-acknowledgement`, `test_a_crash_inside_an_exclusive_json_write_leaves_no_second_record` |
| 10 | Iceshelf transaction, lease, and publication | Iceshelf | PostgreSQL job, lease, and publication rows | Iceshelf-specific | Iceshelf's job and lease logic | Iceshelf's publication tests |

The quoted names are the test identifiers of the kill matrix in
[tests/test_recovery_matrix.py](../tests/test_recovery_matrix.py): the consumer process is ended
with SIGKILL at that boundary and then started twice more. Each case checks the list above
against the files on disk, not against a report. Scanner intake through the promoter, eSCL, and
mail has its own fault points and tests (`tests/test_promote_recovery.py`,
`tests/test_escl_recovery.py`, `tests/test_mail_recovery_evidence.py`).

## Runbook

### After a crash, a kill, or a lost worker

1. Do not apply again. Read `run_status` of the run directory (`iceshelf-capture status DIR --json`).
2. No run directory: apply the stored plan.
3. `resumable`: apply with `resume`, with the same plan, sources, isolation mode, and limits, on
   the installation that started the run.
4. `complete`: check the receipt against the plan and the manifest, then publish from it. The
   host's store and acknowledgement steps are written so that repeating them changes nothing.
5. `blocked`: stop and involve an operator. Publish nothing from that directory.

A second worker that starts while the first still holds the run gets `RUN_BUSY`, publishes
nothing, and leaves the run `resumable`. The lock is released by the kernel when its holder
dies, so the same start succeeds afterwards
(`test_a_second_worker_does_not_take_over_a_run_that_is_still_held`).

Capture's lock covers the run directory only. The host's own steps need the host's lease: two
starts that both store the same document can overwrite each other's unfinished file. The
reference consumer holds an exclusive lock on its work directory for the whole start; a second
start stops at stage `lease` and changes nothing
(`test_two_starts_never_work_on_one_job_at_the_same_time`).

The lease gives exclusivity, not ownership. The reference consumer therefore keeps a fixed
layout for its three directories and checks it, read-only, at the start of every start:

| Directory | What may be in it |
| --- | --- |
| `job/` | `plan.json`; `run/`, a real directory that belongs to Capture and is not entered; the `.spdf-` file with eight random characters that `write_new_json` leaves when the process dies between its link and its cleanup |
| `store/` | `<sha256>.pdf`; the private file `.<sha256>.tmp` of a document that was being stored |
| `acknowledged/` | `<plan digest>.json`; the temporary file of `write_new_json` |

Each directory is absent or a real directory, and each entry a regular file. Anything else stops
the job at stage `lease` and stays as it is: an unknown name, also a hidden one or one that
only resembles the host's temporary files; a symlink, a FIFO, or a file in place of a directory;
a symlink or a directory under an expected name. Only when the whole layout is as the host left
it does the cleanup remove the host's unfinished files
(`test_an_entry_the_host_did_not_create_stops_the_job_and_stays`,
`test_cleanup_removes_exactly_this_hosts_unfinished_files`).

### A run directory without a journal

Apply creates the run directory, takes its lock, and then writes the journal's first record.
A process that dies in between leaves a directory that holds nothing but `.spcap/lock`. While the
process lives and holds the lock, status answers `resumable` with `writer_active`; after its death
status reports `blocked` with `journal_missing`, resume is rejected with `RUN_BLOCKED`, and a fresh
Apply with `OUTPUT_EXISTS`. Capture does not guess that such a directory is its own.

Keep this rule.
A live writer paused just before the first append presents exactly the same empty lock and
missing journal as a writer that has died. Removing or adopting either path by its appearance
can give a second writer access to the same job.

1. Pause dispatch and reacquisition of this job. Stop or wait for every host and Capture writer
   and take the host's exclusive job lease. Check the stored plan, original and host publication
   records before choosing a new run.
2. Preserve the ambiguous directory and assign a fresh run path to the verified job. If the
   host requires its fixed run name, keep the lease and move the entire directory to a new,
   unused quarantine name on the same filesystem, outside the job's managed layout. Preserve
   unexpected entries for investigation.
3. Start the job with its accepted plan under the host's usual lease. Verify the new receipt
   and the host acknowledgement before releasing the job for other work.

The reserved-directory test pauses an actual Apply while it holds the writer lock. Two other
host starts stop at the lease, fresh Apply and resume both refuse the directory, and its files
stay intact. After the original process dies, two further starts report `journal_missing`.
The test then quarantines the directory under the host lease and verifies that two starts of
the repaired job leave exactly one publication.

### After an I/O failure

A full disk, a read-only file system, or a missing permission surfaces as `IO_ERROR` with the
errno name; inside the worker as `WORKER_CRASH` with the context `worker: os_error`, or as
`RESOURCE_LIMIT` for the file-size limit. The host knows which of its steps was running; the
reference consumer prints it as `stage`. Remove the cause and start the job again: the rules
above apply unchanged. Exercised by making the operation itself fail
(`test_an_io_failure_names_its_stage_and_the_next_start_recovers`):

| Failing operation | Error | State afterwards |
| --- | --- | --- |
| `fsync` of an output that Apply stages | `ENOSPC` | Run `resumable`, the `.tmp` file left without a journal record |
| Link that publishes an output inside the run | `EROFS` | Run `resumable`, output staged and not published |
| Write of the document into the host's store, stopped halfway | `ENOSPC` | Run `complete`, half a document under the private name, no final name |
| Link of the document to its final name | `EACCES` | Run `complete`, complete private file, no final name |
| Link of the acknowledgement | `EROFS` | Run `complete`, document stored, no acknowledgement |

These operation-level tests replace one `os` call to exercise precise boundaries such as a
partial write. A second, opt-in drill exercises kernel-reported errors with strict workers on
a synthetic three-page job. On Linux, run `uv sync --locked` and
[`scripts/check-recovery-volumes.sh`](../scripts/check-recovery-volumes.sh) as an ordinary
user. It needs working strict isolation, util-linux's `unshare`, `mount` and `umount`, and
permission to create a private user and mount namespace.

| Real condition | Failure seen by the host | Repair |
| --- | --- | --- |
| The 2 MiB tmpfs holding a resumable run has zero free blocks | `process`, `ENOSPC` while staging the PDF. The run has an unfinished temporary file | Release the drill's filler file and resume |
| The tmpfs holding the host document store is mounted read-only | `publish`, `EROFS` after the Capture receipt | Remount the store read-write and publish from the receipt |
| The unprivileged host has read and search permission only on its store directory | `publish`, `EACCES` after the Capture receipt | Restore the host's write permission and publish from the receipt |

Each failed attempt must report `IO_ERROR`, preserve the original hash and leave the store
and acknowledgements empty. After repair, two new consumer processes verify page occurrences,
the receipt and the stored document. The second start must retain the same files and the one
acknowledgement. The drill prints the time from the first restart to verification. Its
mounts, filler and cleanup are confined to the drill's temporary directories.

### Restore from a backup

A coordinated backup of one job contains the original, the host's plan, the whole run directory
including `.spcap/journal.jsonl` and `COMPLETE`, the host's stored documents, and its
acknowledgements. Restored into an empty directory at another path, the job continues with
`kept` for the run and for the acknowledgement; no file changes
([tests/test_recovery_restore.py](../tests/test_recovery_restore.py)).

A backup with one component missing or damaged behaves as follows on the next start:

| Component | Damage | Outcome | Changes on disk |
| --- | --- | --- | --- |
| Original | Missing | `failed`, `IO_ERROR` (`ENOENT`), stage `accept` | None |
| Original | Replaced by another PDF | `rejected`, `PLAN_STALE`, stage `review` | None |
| Host plan | Edited | `rejected`, `PLAN_INVALID`, stage `accept` | None |
| Host plan | Missing | Recovered once the run is verified: the reference consumer derives the same plan from the original, and the receipt binds it | The plan file, with the same bytes |
| Run directory | Missing, with an acknowledgement or a stored document present | `stopped`: a job with published documents has no run directory | None |
| Run directory | Replaced by an unfinished run, with published documents present | `stopped`: a job with published documents has an unfinished run | None |
| Run directory | Replaced by another valid run of the same plan with other output bytes | `stopped`: the acknowledgement names other documents; without an acknowledgement, the store holds a document that the receipt does not name | None |
| Run directory | Replaced by a run with the same output bytes, for example a copy | Continues with `kept` | None |
| Receipt `COMPLETE` | Missing | `stopped`: run blocked, `complete_invalid` | None |
| Output PDF or manifest | Damaged | `stopped`: run blocked, `complete_invalid` | None |
| Journal | Damaged | `stopped`: run blocked, `journal_invalid` | None |
| Journal | Missing | `stopped`: run blocked, `complete_invalid` | None |
| Stored document | Missing | Recovered from the verified run | The document, with the same bytes |
| Stored document | Damaged | `stopped`: stored document differs from its receipt | None |
| Stored document | A second one that the receipt does not name | `stopped` | None |
| Any of the host's directories | An entry outside the layout, or an entry or directory of another type | `stopped` at `lease` | None |
| Acknowledgement | Missing | Recovered: recorded again from the receipt | The acknowledgement, with the same bytes |
| Acknowledgement | Names other documents | `stopped` | None |
| Acknowledgement | Truncated or not text | `stopped`: the acknowledgement is unreadable | None |
| Acknowledgement | One of another plan | `stopped` | None |

Five rules follow, and the reference consumer checks all of them before it writes or removes
anything ([tests/test_recovery_host_state.py](../tests/test_recovery_host_state.py)):

1. The verified run directory is the source of truth for the host's own store and
   acknowledgement, so those two can be rebuilt from it.
2. What is already published must be exactly what the receipt names. An acknowledgement is
   compared with the receipt, and so is every stored document, acknowledged or not: a
   publication can die after it stored a document and before it acknowledged it. A document
   the receipt does not name, or an acknowledgement of another plan, stops the job. The fixed
   layout above is what makes this comparison complete: a document under another spelling of
   its name, in a subdirectory, or behind a symlink never reaches it, because the start has
   already stopped.
3. A stored document or an acknowledgement beside a missing or unfinished run never leads to a
   new Apply or a resume. Publication follows the receipt, so such a document belongs to
   another run.
4. The original lies outside the host's work directory, also when it is reached through a
   symlink. The host creates, links, and removes files there; an original named like one of the
   host's temporary files was deleted by the cleanup before this rule existed.
5. A start that stops because of the state it finds creates nothing. The work directory has to
   exist. The plan is built from the file and not from the inventory alone, so a source that
   Apply would refuse for the chosen layout, for example a page with a form field that is used
   twice, is rejected before anything is stored. The host's plan is stored when a new run is
   about to start. A lost plan is stored
   again after the verified receipt bound it and every comparison of the publication passed,
   and before the first document is stored, so a failure of that write leaves nothing
   published. Every comparison of the publication step happens before its first directory or
   file is created.

Rules 2 and 3 exist because output bytes depend on the time at which a run writes them (the PDF
document ID). Two runs of one plan usually produce different bytes; in a measurement they were
equal exactly when both wrote within the same second. A second run is therefore a different
document unless its hash says otherwise, and the comparison is always by hash. A host whose
plan records an operator's decisions cannot derive it again the way the reference consumer
does; it restores the plan from the run's `plan.json`.

### Upgrade

An interrupted run is finished only by the installation that started it. Resume compares the
package version, the pikepdf and qpdf versions, the isolation mode, and the limits with the
journal's `started` record; any difference is `RESUME_MISMATCH`, and the run directory stays
unchanged and `resumable`.

1. Before the pinned wheel moves, finish or abandon every `resumable` run.
2. If an interrupted run is found after the upgrade: finish it with the retained original wheel
   and its native dependencies, or abandon it and start a new run in a new directory. The second
   choice is explicit; Capture never converts a resume into a new run.
3. Completed runs stay valid. Status and publication bind hashes, not the package version; a
   resume of a completed run is rejected with `RUN_COMPLETE` as before.

Retained versions: the wheel by hash, and the pikepdf and qpdf versions of every installation
that may still have an unfinished run.

## Measured

Workstation of the [compatibility measurements](compatibility.md#measured-combinations), strict
isolation, Python 3.12.13, a synthetic three-page job, 2026-11-10. Median of three runs each.

| Start | Wall time |
| --- | --- |
| Uninterrupted job, from source to acknowledgement | 0.87 s |
| After a kill inside Apply (`after-started`, `after-published-result-1.pdf`) | 0.75 s |
| After a kill past the receipt or inside the host's store step | 0.31 s |

These are times of the mechanism on a small job; they are not recovery objectives. Capacity and
recovery objectives for the pilot are selected by the operator.

In one local run of the real-volume drill on 2026-11-19 (Python 3.12.13, strict), the first
restart after repair verified the receipt, document and acknowledgement in 1.94 s for full
staging storage, 0.81 s for a read-only store and 0.68 s for denied store permission. All three
kept the original hash and accounted for every source-page occurrence. A second restart
preserved the files in each completed job, including the single publication and its
acknowledgement.

Data-loss window under process death: none for a transition whose marker is on disk; the work
of the interrupted step is repeated. Power loss is outside the guarantee: the code fsyncs files
and directories, but no power-loss test exists
([architecture](architecture.md#run-journal-and-resume-s1b3)).

Upgrade drill with a released wheel, same day: a run was started with 0.1.0a17 (the wheel
Iceshelf vendors) and killed after its first output. On 0.1.0a20, status reported
`resumable`, resume was rejected with `RESUME_MISMATCH`, and the hashes of all files in the run
directory were unchanged. 0.1.0a17 then resumed the run to `COMPLETE`. On 0.1.0a20, status
reported that run as `complete`, a resume was rejected with `RUN_COMPLETE`, and a new run of the
same plan in a new directory completed. The suite repeats the sequence with a changed version
number (`test_an_interrupted_run_is_finished_only_by_the_installation_that_started_it`).

## Not exercised

| Item | State | Owner |
| --- | --- | --- |
| Drill on the target host, with its volumes and container limits | NOT_RUN | Operator |
| Recovery time and data-loss objectives | Not selected | Owner |
| Crash inside `write_new_json` between its link and its cleanup | Not killed there (the function has no fault point); the resulting files were placed by the test | — |
| Power loss | NOT_RUN | Outside the stated guarantee |
| Retention of `acknowledged/`, receipts, and run directories | Eligibility rules and starting events decided (2026-12-03, [ADR 0004](decisions/0004-pilot-operating-profile.md#storage-ownership-acknowledgement-backup-scope-and-retention-eligibility-189-2026-12-03)); numeric durations and any smaller retained set remain open until selected and drill-verified | Owner |
