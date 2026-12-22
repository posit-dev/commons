This repository is a monorepo holding two implementations of commons: the R package in `pkg-r/`, the Python package in `pkg-py/`, cross-language spec fixtures in `tests/shared/`, and the shared artifacts both packages ship in `prompts/`. Read `pkg-r/README.Rmd` to understand the goal of the project, and `README.md` for how the two packages relate.

Work from the relevant package's directory, not the repository root: `pkg-r/` for R (`devtools::load_all()`, `R CMD check`) and `pkg-py/` for Python (`uv run ruff check`, `uv run pyrefly check src tests`, `uv run pytest`). CI is scoped the same way. Run all of a package's checks before pushing; the pyrefly invocation needs its explicit `src tests` paths, because with none it consults the repo's git ignore files and a worktree checked out under an ignored directory silently type-checks nothing.

The documentation sites are the exception, because they are published as one tree: the landing page at the root, the R site under `r/`, and the Python site under `py/`. `scripts/preview-docs.sh` builds both into that tree and serves it, so a change can be read in place. It skips a site whose toolchain is missing rather than failing. Only the Python site gets a pull request preview; the R site follows the usual R package arrangement, where `r/dev/` tracks the development version and `r/` is redeployed by hand at release. The Python site is assembled by [great-docs](https://posit-dev.github.io/great-docs/) from `pkg-py/great-docs.yml`, which wraps Quarto rather than replacing it, and publishes the versions listed there: the current release at `py/` and the development version at `py/v/dev/`. Updating that list is a step in cutting a release, not something the build infers.

Use soft wrapping for prose in Markdown files, including skills and vignettes.

Both packages are first-class implementations. Never describe the Python package as a port, translation, or mirror of the R one, in code comments, docstrings, documentation, commit messages, or package metadata. Where one implementation needs to point at the other, name the shared contract that governs them both, or refer to the sibling file plainly.

`pkg-py/docs/03-feature-parity.qmd` tracks the features that the R package has and the Python package does not have yet. When a pull request adds a user-facing feature to the R package only, add a row for it in the same pull request. Remove the row in the pull request that adds the feature to the Python package.

Anything both implementations must agree on belongs in `tests/shared/` as an executable fixture read by both suites, not as prose and not as a per-language copy. A Python-only or R-only copy of a shared behavior is a review defect. See `tests/shared/README.md`.

Artifacts both packages ship, rather than behavior both must implement, live at the repository root instead: `prompts/` today. Neither an R package nor a wheel can read a file outside its own directory, so `scripts/sync-shared.sh` copies each source into the packages, the copies are committed, and CI fails when one is stale. Edit the root source and re-run the script; a hand-edited copy is a review defect. See `prompts/README.md`.

This governs behavior a user can observe, not implementation detail. Each package should read idiomatically in its own language, and minor differences between them are fine. Weigh how often a difference would surface and what it costs when it does: a rare one that fails safely is cheaper to accept than to engineer away. See `tests/shared/README.md` for the worked example.

When writing about provenance, use "provenance tag" for the internal A/B/C code, "provenance outcome" for the answer-level classification (`Trusted`, `Cited`, or `Untrusted`), and "provenance marker" for the visible UI element.

The agents commons builds don't know what "commons" is, and neither do their end users. Keep the name out of model-facing text: prompts, skills, tool descriptions, and markup the model writes, like the `<citation>` tag. Names only developers or the browser see, like exported functions and CSS classes, are fine.

`commons` supports the published table-level `definitions` field in `data-dict.yaml`. Definitions use data-dict's expression language and are compiled to the attached source's SQL dialect. commons temporarily ports the definition-specific export logic until a data-dict R package is available; see [commons #115](https://github.com/posit-dev/commons/issues/115) for the integration design.

When writing tests for either package, refrain from excessive mocking. Instead, prefer testing the real, live path, skipping the test when the needed package or API key isn't available. Broadly, refrain from `expect_match()` for text that is unconditionally included in a prompt or tool description, and `expect_no_match()` for text that has no feasible path to end up in the prompt or tool descriptions.

Call a test stand-in for an external service a "fake", as in `pkg-py/tests/_connect_fake.py`. Use that word in file names, helper names, comments, and shared fixture keys, never "double".

In Python tests, a module or test docstring says what behavior is tested and why it matters. A docstring that only names the subject, such as "The span around each turn", tells a reader nothing the file name does not.

The live Snowflake and Databricks tests read their connection variables from the environment. A developer may keep those variables in a git-ignored `.env` file at the repository root (`.env.example` is the template), which `pytest` and `devtools::test()` read when it exists, so run the tests as usual (see `pkg-py/tests/README.md` and `pkg-r/tests/testthat/README.md`). Never print, echo, or commit the values in that file.

Release tags are prefixed per package: `r-v*` for the R package, `py-v*` for the Python package. To release the Python package, use the `release-py` skill in `.agents/skills/`. It writes `pkg-py/CHANGELOG.md` from the merged pull requests, so a pull request does not add its own entry.

## GitHub etiquette

**When you write GitHub issues and PR descriptions, be extraordinarily brief.** Simple changes can be accompanied by a single sentence PR description, preceded by a "Closes #n" tag if relevant. More complex sentences should be described in a few sentences at most. For the PR descriptions of more complex changes, feel free to keep the PR description itself to a sentence or two and then self-review after filing, leaving (at most 3) comments inline where they're relevant (in a sentence at most).

Feel free to write more thorough descriptions inside of default-closed markdown collapsibles with a title that clearly notes that the contents are agent-written.

Consider the prose in issues and PR descriptions to be as important to refine as the code itself. Be _very_ concise, yet clear. Before you file issues and PRs, think for a while and iterate on the prose several times until you're confident you've phrased your writing naturally and understandably.

Use the "simple-english" skill, if available.

## Issue tracking with kata (optional)

Work on the Python implementation is tracked in [kata](https://www.katatracker.com/), a local-first issue ledger. `.kata.toml` binds this repository to the `commons` project; the ledger itself is machine-local, so adopting kata is per-developer and entirely optional.

**If `kata --version` does not succeed, skip the rest of this section** — nothing else in this repository depends on it. If it does, treat kata as the system of record for intent and follow the contract below.

<!-- BEGIN KATA (managed by `kata init --with-agents`; condensed from `kata quickstart --format contract`, which prints the canonical version) -->
- Never `kata delete` or `kata purge` without explicit user authorization.
- Search before creating (`kata search`), and prefer commenting on an existing issue over opening a duplicate.
- On claiming or starting an issue, mark it actively tracked: `kata meta set <ref> work.attention ok`. If the work happens on a dedicated branch, stamp it once: `kata meta set <ref> work.branch <branch>`.
- Keep the live signal truthful: `work.attention` is `ok`, `stuck` (cannot proceed), or `needs-human` (want input or review; you may keep working), each with a one-line `work.attention_msg` explaining why. Never end a session with a stale signal: either close the issue or set the pair to reflect the hand-off.
- Closing asserts the work is complete. Close with substantive prose and typed evidence (`kata close <ref> --done --message "..." --commit <sha>`), one issue at a time as each is verified, not in a batch at the end. If it is not done, use `kata label add <ref> needs-review` plus a comment on what remains.
- Parking work: `kata schedule <ref> <date>` when a start date is known, `kata meta set <ref> someday true --json-value` when it is not. Both keep an issue out of `kata ready` and `kata next`.
- Relationships: `--parent` expresses containment and roll-up only and does not gate readiness, though a parent cannot close with open children. Use `--blocks` / `--blocked-by` only for real prerequisites, since those gate `kata ready`. Use `--related` for context.
- Delegating: create each child with `--parent`, `--meta work.branch=...`, and an idempotency key, then join with `kata wait <refs> --until attention --any`. As coordinator you read `work.*` and never write it on issues you delegated.
- One writer per metadata key, and `work.*` on a closed issue is meaningless: never write it there, ignore it when reading.
<!-- END KATA -->
