# Releasing the Python package

This page is for maintainers. To cut a release, use the [`release-py`](../.agents/skills/release-py/SKILL.md) skill with a coding agent, or do its steps by hand. The skill writes the section for the release in [`CHANGELOG.md`](CHANGELOG.md), prepares the release pull request, and asks you before it publishes.

## How publishing works

The [`py-release.yaml`](../.github/workflows/py-release.yaml) workflow builds the package and publishes it to PyPI when you push a tag for a Python release. The workflow uses PyPI trusted publishing, so no API token exists. Before it publishes, it makes sure that the tag matches the version in the built wheel.

Release tags have a prefix for each package: `py-v` for Python and `r-v` for R. The R package has its own process.

## Documentation versions

The docs site lists its versions in [`great-docs.yml`](great-docs.yml). great-docs builds every version from the current files, so an entry in the list does not keep the documentation of a release as it was. After a release, the pages for that release also show changes that are merged later.

## If a release fails

- If the workflow fails before the upload to PyPI, delete the tag locally and on GitHub, fix the cause, and tag again.
- If the upload succeeded, PyPI does not accept that version again. Fix the problem and release a new version.

## PyPI setup

This setup is on PyPI, not in this repository, so it is written down here. You need it only if you change the workflow or the PyPI project.

- The PyPI project has a trusted publisher with these values: owner `posit-dev`, repository `commons`, workflow `py-release.yaml`, and no environment.
- If you rename or move the workflow file, update the trusted publisher on PyPI first. Otherwise, the next release fails with an OIDC error.
- There is no Posit organization on PyPI. Individual maintainer accounts own the project, so a new maintainer needs one of the owners to add them.
