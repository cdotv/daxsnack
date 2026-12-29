# Public release boundary

Daxsnack publishes its application, trading rules, optimized parameters, simulations, research results, tests, documentation and tooling. Trading logic and performance are public. Keep credentials, private personal and account data, sensitive deployment information and material without redistribution rights outside the release.

## What travels

The existing private repository is the source. The public repository has independent Git history. Schema 6 in `public_export.toml` maps reviewed sources to literal targets. New ordinary tracked source files receive same-path mappings automatically. Adding an unclassified file blocks validation and reports its path. New data, unusual formats, hidden paths, executable sources and binary assets require review. Keep binary pins tied to the exact file and review metadata and rights before changing a digest. The public index permits only regular non-executable files. Invoke shell tools with Bash.

The shared source is canonical. The renderer applies the local deployment substitutions, safe authentication defaults, test fixtures and formatting in `tools/public_transforms.py`. The small public scaffold supplies environment-based settings, CI and dependency locks, documentation, examples and the optional display provider. Application features use the same strategy modules, management commands and views. Live access and new live orders require separate opt-ins. The command schedules are commented examples with generic directories.

## Deliberate exceptions

* Exclude Git internals and history, machine-local automation state, owner progress records, raw private scanner rules, finding fingerprints and historical audit reports. These identify local environments or refer to a particular private review. Publish the release tooling, tests, policy, manifest and tool dependency locks.
* Replace environment files, private settings and operator defaults with configuration examples. Keep only the public copyright attribution. Substitute an installation-specific dependency set, ignore rules and development settings. Use source CSS and JS with static collection in place of deployment-generated minification.
* Preserve approved research and search outputs. Remove private Git links from history records. Publish the historical backtest transcript without machine prompts, private paths, authentication diagnostics or raw request URLs. The archived patch concerns an earlier command and is for reference only.
* The position example uses simulated records with replacement identifiers, sizes and balances. The example home payload omits financial state. Synthetic equity and Monte Carlo outputs replace personal financial history. Never include a real account snapshot, order identifiers, session file, subscriber database, runtime cache, lock or log containing raw personal data.
* Supply provider candles locally under the operator's own data agreement. There is no redistribution grant in this source tree for the broker feed. The instrument configuration, research results, signal rules, loaders and synthetic examples are available independently.

## Maintainer workflow

1. Inspect the private diff, including additions. Run `python tools/run_tests.py` with the verification environment, review all new data and update explicit paths or pins when needed. The private launcher formats staged Python. The private pre-commit hook checks staged blobs. Commit the source before synchronization.
2. Enter the existing sibling public checkout on main. Run exactly `git add -A` using the installed scoped Git launcher. It renders from committed files into a temporary directory, validates the projected content, runs pinned Gitleaks and detect-secrets, checks dependencies, formatting and offline tests, then checks for conflicting edits and stages the approved files. A conflict requires reconciliation in the source. Never discard an independent public edit.
3. Review the staged diff and check `git diff --cached --check`. The public pre-commit hook rechecks the staged tree. Retain signing. The pre-push hook requires signed, linear, fast-forward history, verifies the tree and requests preflight CI plus the Actions, Python and JavaScript/TypeScript CodeQL checks before main advances. A push starts external publication on the preflight branch.
4. For a full audit use `tools/audit_public_release.py` in the private repository with its reviewed tools environment. Pass the manual review confirmation only after reviewing all files. Never accept findings in bulk. Check each alert against its source and provenance. The digest of the sorted findings includes filenames, positions, types and finding hashes. Changed fingerprints require fresh review. Keep raw reports private.

The preview builder creates only an ephemeral directory. It never initializes a repository or installs hooks. Check the effective paths with the validator. Changes to path policy, renderer, scanner configuration, tests, action pins and deployment defaults deserve special review.

### Preflight evidence

Use an authenticated GitHub CLI with read access to checks and code-scanning results. The automation compares the preflight ref and candidate SHA, checks all four expected jobs from the reviewed GitHub application, and matches each CodeQL upload to its language and job interval. It requires valid rule counts, no analysis errors or warnings, zero results and zero open alerts. Two consecutive matching observations are required. Stale data, missing access, an unexpected ref or a timeout cannot approve a release. GitHub enforces the final rules on main. An analysis job can succeed even when it reports findings.

Each signed intermediate commit is also checked with the scanners. When later commits add files, a prior tree must still match its own signed inventory exactly and every entry must remain approved by the current policy.
