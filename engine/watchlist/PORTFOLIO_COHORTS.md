# Issue #13 V1.1 Phase 1A

Phase 1A runs offline through a separate command that is OFF by default.
The Watchlist publisher, official ledgers and exit research run independently.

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
  holding. Otherwise require verified open and basis before applying the
  frozen two-sided buy zone and stop. A valid open beyond those boundaries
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

Run from the repository root. Set `PORTFOLIO_COHORTS_ENABLED=true` only for
an approved isolated run.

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
withheld. The command uses the existing local cache reader and market-specific
session-finality checks. Supply a trusted private cache in a separate directory.
Both commands exit before any evidence, cache, or output access when OFF.

## Split and halt evidence

The input cache must carry reviewed split coverage for the ticker and session
on each bar used for the signal anchor, entry or holding path. The trusted
cache preparer attaches the following columns to the private price frames.

| Market | Numeric value | `_split_source` | Evidence behind the value |
| --- | --- | --- | --- |
| KR | `_split_ratio` | `krx:corporate_actions` | Reviewed KRX corporate-action records covering the listed security and session, aligned to the pykrx adjusted-price series |
| US | `Stock Splits` | `yfinance:actions=True` | Reviewed corporate-action results from an explicit actions request, aligned by ticker and session to the Yahoo adjusted-price series |

For both markets `_split_evidence` is the lowercase SHA-256 of the retained
review record. The review must establish coverage, identity, effective date,
and the provider's meaning of the reported value. It must distinguish an
explicit zero from a blank, inferred, or omitted result. Retain the source
record, review record and private cache together. The engine checks the
supported source and reference format on the trusted input and seals these
values with the prices. The existing pykrx adjusted OHLCV and the official
Yahoo price download alone provide insufficient corporate-action evidence.
Zero certifies no split only when the evidence fields are present and valid.
Any nonzero ratio or unverified value withholds the affected evaluation,
including on a confirmed halt. An attestation correction changes the saved
price prefix even when its numeric value stays zero.

The KR coverage guard remains through 2026. Next-session entry and maturities
requiring 2027 calendar review fail with `CALENDAR_REVIEW_EXPIRED`. The guard
requires reviewed KRX cash-market closures and exceptional trading hours
before extension. December 2026 entry dates can yield valid shorter horizons
while a 20-session maturity is withheld.

## Private snapshot and backup

The output subdirectory `portfolio_cohorts/v1/` holds the contract,
immutable inputs by market and session, content-addressed evaluation
revisions for changed results, any late evidence receipts, and a checksummed
atomic summary. A late receipt records lineage without rewriting the frozen
decision. Identical results reuse the existing revision. Under the writer
lock, capture and evaluate verify the contract, compare summaries, check the
input, and measure the proposed summary before writing any JSON. An envelope
larger than 4,000,000 bytes halts with `RESEARCH_SUMMARY_LIMIT` and leaves
the JSON file list and bytes intact, including stale summary copies.

`committed-summary.json` is the checksummed commit record. A first capture
initializes that record and the two mirrors to an empty summary before staging
the first input. A write stages the immutable input and evaluation revision,
retains the preceding committed summary in `previous-summary.json`, then
replaces the commit record atomically. It next replaces
`recovery-summary.json` and `summary.json`. Input and revision files staged
before the commit point can be reused on retry and confer no price seals by
themselves. The next writer verifies every available summary against the
commit record. It resumes only if all price seals and evaluation ordering
are preserved, including when both mirrors were restored to older copies.

Keep the full tree in private, persistent storage outside official publishing
paths and Git history. While the writer is stopped, back up `contract.json`,
`inputs/`, `evaluations/`, `late-evidence/`, `summary.json`,
`recovery-summary.json`, `previous-summary.json`, and
`committed-summary.json` together when present.
Verify the snapshot in a separate temporary root before restoring it. Inspect
the contract, commit digest, and referenced revision digests against the
latest independently retained backup or commit digest. If a nonempty store
has a missing or damaged commit record or mirror, hold the study for manual
recovery from a verified backup. During an interrupted empty initialization,
the verified empty record permits the missing mirrors to be initialized on
retry. A coherent rollback of the commit record and all comparable summaries,
including restoration of an entire older store, requires independent proof
of the latest state to detect. A surviving unreferenced evaluation can also be
an interrupted write. The atomic replacement order protects against process
interruption. Filesystem and power-loss durability require separate verification.

The app needs only a copy of the checksummed `summary.json` and the
approved `contract_hash` pin. A separately managed private GitHub Release
can hold that one asset under the `portfolio-cohorts-v1` tag. Give the app
read-only contents access scoped to that private repository. The review and
export process and access provisioning are separate from this command.

Track the byte count of the primary summary and the cohort count to estimate
capacity. A synthetic two-candidate US cohort occupied about 3.8 KB in the
summary after all horizons matured. At roughly 500 annual KR and US cohorts,
the 4 MB cap would be reached around 2.1 years from the start of collection.
The private backup tree includes an extra copy of the summary in the commit
record and grows as evaluations and immutable inputs accrue.
Recheck the projection with prospective data and plan a storage change before
the projected cap date.

## Review fixes and existing results

Market-specific cache finality is checked through the official engine's
existing read gate before any simulation. In particular, an old acquisition
flag on a KR special session cannot certify its close.

Completed trades seal cohort/ticker price prefixes, including independent
halt and split attestations. Before evaluating any strategy or horizon, every saved
prefix is checked against the same filtered price input. A changed or missing
prefix withholds all plans using that ticker, including newly maturing and
pending horizons. The original checkpoints survive withheld evaluations.
Normal extensions are hashed only through the previously sealed dates.

Duplicate evidence is merged within the decision cutoff by the original
publication activity, independently of input order. Conflicting availability,
receipt fields or manifest hashes withhold the edition. An established study
with a missing or inconsistent commit record requires independent recovery
evidence before retrying.

The calculation contract hashes changed with these fixes. Existing sealed
directories from an earlier calculation contract remain protected by the
version/hash guard. Keep those results intact and use a separate private output
root for the revised calculation contract. No historical outcome migration or
price reconstruction is performed. Legacy per-strategy seals are rejected if
present without the original shared price evidence.
