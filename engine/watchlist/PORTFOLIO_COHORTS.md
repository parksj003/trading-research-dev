# Issue #13 V1.1 Phase 1A

Development-only, offline Phase 1A. The main publisher, schedules, official
files and exit research registries are outside this path.

## Frozen simulation contract

- Each KR or US completed core session has its own 100-unit, local-currency
  virtual principal and no positions. Fractional units are a simulation
  assumption. The next exchange session is the sole entry session.
- Decision time is one minute before the reviewed next open, in both markets.
  This is a research cutoff. The ordinary calendar and reviewed special opens
  apply, including the existing KR coverage guard. Require the last complete
  edition provably available strictly before the cutoff. An unresolved tie,
  withdrawal, evidence gap, stale track or missing edition is withheld.
- Eligible names are the published selected/Actionable rows in the published
  buy zone with current price, observed volume, verified risk/classification
  and ready track sessions. Use the existing allocation order. Keep the whole
  ordered eligible list, even when fewer names are allocated. Conflicting
  duplicates are withheld. An independently verified empty list is no_candidate.
- Sequential uses the existing allocator on the common eligible inputs.
  Equal amount starts from market exposure / min(10, eligible count). In
  both arms cap each name by published sizing and the per-trade risk computed
  at its highest permitted price. Equal amount trims sector, theme, then
  portfolio exposure and risk proportionately. Both arms reserve buy costs,
  floor to 0.1 percentage points and discard sizes below 2%. Quantity is fixed
  at the maximum entry price. Both market and overall ceilings apply to the
  single-market virtual pool. No redistribution after trimming or nonfill.
- Costs for each market are 0.15% of entry notional and 0.15% of exit notional
  (fees, tax and slippage combined as a modeling assumption). They are not
  observed brokerage costs or the fixed percentage-point exit registry model.
  The existing sizing slippage parameter remains an independent risk buffer.
- First check that the scheduled session closed by evaluation time. Verify
  the signal price anchor and price basis. On the entry session a confirmed
  halt is a nonfill. A halt requires independent, reviewed source evidence in
  `_halt_evidence` and `_halt_verified=True`, in addition to `IsHalt`.
  These optional private cache attestations are consumed only when present.
  A halt still requires the expected price basis and no split on that bar.
  Existing inferred `IsHalt` flags, zero volume or missing prices alone cannot
  certify a halt. Without that evidence the path is withheld, including during
  holding. The research never manufactures or collects halt attestations. Otherwise require verified open and basis before applying
  the frozen two-sided buy zone and stop. A valid open beyond those boundaries
  is a nonfill. A missing or unverified open is withheld. A fill requires
  verified OHLC to resolve a possible same-day stop. The entry-day low can hit
  the stop after the modeled opening fill. For later bars check a confirmed
  halt first, a valid open at/below stop second, then a valid low touching the
  stop, then the scheduled maturity close. A confirmed halt carries a
  triggered exit to the first verified tradable open at/after a due exit.
  If the horizon close has passed without an executable modeled exit,
  withhold that horizon. A missing price row never behaves as a halt.
- Entry session is day 1. Run 5, 10 and 20 session evaluations separately,
  liquidating at the fixed stop or horizon close. Cash from an early exit earns
  zero. A completed future horizon requires its session close even if an
  earlier stop or confirmed nonfill is already known. Valid no-candidate and
  all-nonfilled cohorts are distinct zero-return outcomes at maturity.
- The 10-day primary metric is mean paired net return difference (equal
  amount minus sequential), within each market and common completed sessions.
  The 5/20-day results are secondary. Show each denominator separately and
  show exposure, risk use, cash and concentration with the result. No causal
  diversification claim, overlapping portfolio compounding or official results.
- The result is a conditional-open simulation. A two-sided fill at the same
  opening price is not evidence of an executable order. Price and sector P1,
  independent validation, and strategy sample thresholds remain outside
  development completion.

## Offline entry points

From `engine/`, with `PORTFOLIO_COHORTS_ENABLED=true` only for an approved
isolated run:

```sh
python -m watchlist.portfolio_cohort_store capture --repo PRIVATE_CHECKOUT --evidence RECEIPTS.json --output-root PRIVATE_OUTPUT
python -m watchlist.portfolio_cohort_store evaluate --market US --session YYYY-MM-DD --data TRUSTED_CACHE_DIR --output-root PRIVATE_OUTPUT
```

The evidence document is a private reviewed input, not an automated source
of receipts. Its fields are `market`, `session`, `observed_through` (an aware
timestamp at or after the decision cutoff), `complete` (reviewed coverage of
the decision window), `screen` (the attested effective source sizing and risk
configuration), `screen_source_commit` (the edition it applies to), and `events`. Publish events contain `kind: publish`, an
existing market-intelligence `receipt` (after/before commit, ref, activity
type, timestamp, and evidence_at when applicable), and an attested
`available_at` for the complete edition. An optional event-level
`manifest_hash` must match the pinned manifest's SHA-256. Withdrawal events contain
`kind: withdraw`, `available_at`, `evidence_at` and `source_commit` of the
withdrawn edition. Scope the events to the named market and core session.
The nightly/core files are read by their pinned commit and verified against
the manifest. Attestations, completeness and screen settings must come from
the approved private operating path. Git timestamps, a current checkout, or
synthetic test data do not establish these facts. Unknown evidence remains
withheld. Trusted caches use the same local pickle reader as exit research.
The module neither fetches prices nor installs a scheduler.

The output subdirectory `portfolio_cohorts/v1/` holds the contract,
immutable inputs by market and session, content-addressed evaluation
revisions for changed results, any late evidence receipts, and a checksummed
atomic summary. A late receipt records lineage without rewriting the decision. Repeated
identical results do not create new revisions. Old cutoffs cannot overwrite
newer evaluations. The writer saves `recovery-summary.json` after the
immutable evaluation and before replacing `summary.json`. A later write
reconciles a valid stale summary with this latest recovery copy. If
`summary.json` is missing, restore it from the verified latest
`recovery-summary.json` while the feature is OFF. Keep the recovery copy
current and do not roll it back with `previous-summary.json`. If the latest
recovery copy is unavailable, keep the study on hold and preserve its files
for review. Keep this directory outside public Git history. The existing
validation page reads only the summary and only after explicit selection
when enabled. OFF performs no research I/O.

## Review fixes and existing results

Market-specific cache finality is checked through the official engine's
existing read gate before any simulation. In particular, an old acquisition
flag on a KR special session cannot certify its close.

Completed trades seal cohort/ticker price prefixes, including independent
halt attestations. Before evaluating any strategy or horizon, every saved
prefix is checked against the same filtered price input. A changed or missing
prefix withholds all plans using that ticker, including newly maturing and
pending horizons. The original checkpoints survive withheld evaluations.
Normal extensions are hashed only through the previously sealed dates.

Duplicate evidence is merged within the decision cutoff by the original
publication activity, independently of input order. Conflicting availability,
receipt fields or manifest hashes withhold the edition. A missing summary
with existing inputs or evaluations requires recovery from the latest copy.
An interrupted first capture that did not produce a recovery copy also
requires review before retrying.

The calculation contract hashes changed with these fixes. Existing sealed
directories from an earlier calculation contract remain protected by the
version/hash guard. Keep those results intact and use a separate private output
root for the revised calculation contract. No historical outcome migration or
price reconstruction is performed. Legacy per-strategy seals are rejected if
present without the original shared price evidence.
