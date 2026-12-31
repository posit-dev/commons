---
name: release-py
description: Use when releasing the Python package (pkg-py) to PyPI, cutting a py-v tag, bumping the version of the Python package, or writing or updating pkg-py/CHANGELOG.md.
---

# Release the Python package

This skill writes the changelog section for a release, prepares the release pull request, and publishes the release. `pkg-py/RELEASING.md` explains how publishing works and how to recover from a failed release.

A push of a `py-v*` tag publishes to PyPI immediately. PyPI never accepts the same version twice. Push the tag only after the user approves that tag and commit in the current conversation.

## 1. Choose the version

If the user did not give a version, propose one from the changes and ask. Write it as PEP 440 normalizes it: `0.2.0rc1`, not `0.2.0-rc1`.

## 2. List the changes

```bash
git fetch origin --tags
last=$(git tag --list 'py-v*' --merged origin/main --sort=-creatordate | head -1)
git log --first-parent --format='%h %s' "$last"..origin/main -- :/pkg-py/src :/pkg-py/pyproject.toml
gh api repos/posit-dev/commons/commits/<sha>/pulls --jq '.[] | "\(.number) \(.base.ref) \(.merged_at) \(.title)"'
```

If this release is final and the last tag is a prerelease, start from the last final release instead.

The last command can list several pull requests for one commit. Use the merged one whose base is `main`. A commit that has none was pushed directly: link the issue that its message names, or the commit.

Select changes by the files they touch, because some Python pull requests have no `py` label. Read the diff of each one. The description can omit a change that users see, such as a new error.

## 3. Write the changelog section

Add the section above the previous release in `pkg-py/CHANGELOG.md`:

```markdown
## <version> (<YYYY-MM-DD>)

### Breaking changes

- <What changed, and what the user must do> ([posit-dev/commons#<n>](https://github.com/posit-dev/commons/issues/<n>)).

### New features

### Bug fixes
```

Use the date on which you plan to push the tag. Correct it before the pull request merges. Put a speed improvement under "New features". Omit a heading that has no entries. Each entry has these parts, in this order:

1. What the user can now do, or what now happens, with the exact name of the function or argument.
2. What the user must do, if anything.
3. A link. Link the issue that the change closes. If there is no issue, link the pull request. If several pull requests build one feature, link their tracking issue and write one entry. If a linked issue is still open, tell the user, because the feature can be incomplete.

Include a change only if a person who uses the PyPI package can notice it. Leave out refactors, tests, CI, documentation, and code that no public function reaches yet.

## 4. Verify the section

- Run each claim about the API in a checkout of `origin/main`, with `uv run python <script>` from `pkg-py/`.
- For a breaking change or a bug fix, compare with the release that you started from in step 2. Run the same script against that release, from `pkg-py/`:

  ```bash
  PYTHONPATH=. uv run --isolated --no-project --with 'commons[shiny,tracing]==<that version>' --with pytest --with pandas python <script>
  ```

  The script can import the test helpers, such as `tests._connect_fake`, and `commons` comes from PyPI. Print `commons.__file__` to make sure.
- If a claim needs Posit Connect or a model, use the fakes in `pkg-py/tests/` (`_connect_fake.py`, `_provider.py`). Tell the user which claims you tested only with a fake.
- For each new feature, find out what happens to an app that upgrades and changes no code. If something turns on by itself, or the app restarts, say so in the entry.
- Make sure that every entry has a link, and that the linked issue or pull request describes that change.

Show the user the section and a table of the changes you left out, each with a reason. Continue when the user approves the text.

## 5. Prepare the pull request

On a new branch from `origin/main`:

1. Set `version` in `pkg-py/pyproject.toml`, and run `uv lock` in `pkg-py/`. The version of `commons` is the only change to expect in `uv.lock`.
2. Update the `versions` list in `pkg-py/great-docs.yml`:
   - For a final release, replace the released entry with the new version, and give the `dev` entry the next version. Do not keep the older entry: great-docs builds every entry from the current files, so it would show the new documentation under the old version number.
   - For a prerelease, do not change the list. If the user wants the site to show the prerelease by default, replace the released entry with it, and set `prerelease: true` and `latest: true` on the new entry.
3. Make sure that `pkg-py/docs/03-feature-parity.qmd`, `pkg-py/README.md`, and `docs/index.html` are correct for this version.
4. Run the Python checks that `AGENTS.md` lists, then `uv build`. The version in the name of the wheel must be the version you chose.
5. Open the pull request.

## 6. Publish

After the pull request merges:

1. If `main` has new Python changes that the changelog does not list, stop and tell the user.
2. Make sure that the checks on the merge commit pass.
3. Show the user the tag and the merge commit, and ask for approval to publish.
4. After approval, push the tag:

   ```bash
   git tag py-v<version> <merge commit>
   git push origin py-v<version>
   ```

5. Watch the "Py: PyPI release" and "Py: Docs build" runs. The docs build publishes the files of the tagged commit. If `main` has newer commits, wait for that build, then publish the current site again: `gh workflow run py-docs.yaml --ref main`.
6. Install the new version from PyPI in an isolated environment and import it.

Python releases have no GitHub Release. If the user asks for one, create it with `--latest=false`, because the R package owns "Latest".
