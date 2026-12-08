# Releasing the Python package

This page is for maintainers. It tells you how to publish a new version of the Python package to PyPI.

## How publishing works

The [`py-release.yaml`](../.github/workflows/py-release.yaml) workflow builds the package and publishes it to PyPI when you push a tag for a Python release. The workflow uses PyPI trusted publishing, so no API token exists. It also refuses a tag that does not match the version in the built wheel, so the tag and `pyproject.toml` must agree.

Release tags have a prefix for each package: `py-v` for Python and `r-v` for R. The R package has its own process.

## Before you release

1. Make sure that `main` passes all of the Python checks.
2. In [`CHANGELOG.md`](CHANGELOG.md), change the "Unreleased" heading to the new version number, and add a new, empty "Unreleased" heading above it. Read each entry again: a person who upgrades must understand it without the pull request.
3. Set `version` in [`pyproject.toml`](pyproject.toml), then run `uv lock` so that `uv.lock` agrees.
4. Update the `versions` list in [`great-docs.yml`](great-docs.yml). Make the new version the newest released entry, and give the development entry the next version. The docs site does not find releases by itself.
5. If the release changes what Python can and cannot do, check [`docs/03-feature-parity.qmd`](docs/03-feature-parity.qmd) and the landing page in [`docs/index.html`](../docs/index.html).
6. Merge these changes to `main` in a pull request.

## Release

1. Tag the merge commit on `main`. The tag is `py-v` followed by the version, spelled exactly as PEP 440 normalizes it. For example, `0.2.0rc1` is correct, and `0.2.0-rc1` is not.

   ```bash
   git tag py-v0.2.0 <merge commit>
   git push origin py-v0.2.0
   ```

2. Watch the "Py: PyPI release" workflow run. If it fails on the version check, the tag and `pyproject.toml` disagree: delete the tag, fix the cause, and tag again.
3. When the workflow passes, make sure the new version is on PyPI. The tag push also rebuilds the documentation site.

## PyPI setup

This setup is on PyPI, not in this repository, so it is written down here. You need it only if you change the workflow or the PyPI project.

- The PyPI project has a trusted publisher with these values: owner `posit-dev`, repository `commons`, workflow `py-release.yaml`, and no environment.
- If you rename or move the workflow file, update the trusted publisher on PyPI first. Otherwise, the next release fails with an OIDC error.
- There is no Posit organization on PyPI. Individual maintainer accounts own the project, so a new maintainer needs one of the owners to add them.
