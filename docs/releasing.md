# Releasing

For the maintainer.  Nobody else, and no agent, changes the version or
tags ([decision 0013](decisions/0013-versions-and-releases.md)).

The version lives in `pyproject.toml` and, as uv records it, `uv.lock`.
Between releases it is the next patch as a dev release (`0.2.1.dev0`); at
a release commit it is exactly the tag.
[convco](https://github.com/convco/convco) (`cargo install --locked
convco`) computes the next version from the Conventional Commits since
the last tag.

```sh
task next-version:show                          # what the next release would be
VERSION_OVERRIDE=v0.3.0 task next-version:show  # or choose it
```

## Before tagging

See what the lock file is behind on, and decide whether to take it now:

```sh
task outdated    # changes nothing; `uv run uv lock --upgrade` takes the updates
```

`uv.lock` is not published, so users already run the newest `urllib3` and
`gnureadline`.  Dependabot opens one pull request a month with every
update (`.github/dependabot.yml`), and `task release:commits-and-tag`
repeats this list as a warning, but goes on to commit and tag.

Check the exact `main` you will release, after the last dependency or
tool bump; a passing `pytest` is not enough:

```sh
uv sync --locked --all-extras --group dev
uv run ruff check
uv run ty check
uv run tox run-parallel # every supported Python
task conformance        # the official client scenarios; needs node and network
```

- Bumping dev tools changes what they check.  Ruff 0.17 widened its
  default rules (we now name ours in `pyproject.toml`), and ty 1.0 became
  stricter; neither showed up in `pytest`.  The release workflow runs
  `tox` but not ruff or ty, so nothing later catches them.
- CI runs the conformance suite only on pull requests that touch `src/`,
  so changes pushed straight to `main` have not been through it.
- CI runs on Linux only.  The few tests that need macOS run in
  `task release:check` and in the release itself, or on any branch by hand
  with `gh workflow run test-macos.yaml --ref BRANCH`.
- After a `urllib3` bump, `tests/test_net.py::TestDnsPinning` is the
  canary: pinning uses `connection_from_host` and urllib3's handling of
  `assert_hostname` ([decision 0018](decisions/0018-dns-pinning.md)).

## Tagging

On a clean `main` that matches its upstream, with nothing unpushed (the task
refuses otherwise, because CI would never run on those commits):

```sh
task release:commits-and-tag                    # or VERSION_OVERRIDE=vX.Y.Z task ...
```

That commits the release version, makes a signed tag (an editor opens for
its message), and commits the next dev version.  That last commit says
`[ci skip]`, so pushing `main` starts no CI run; `task release:check`
tests the same code.  It never pushes.  Review,
then push `main` first and check the release would build before pushing
the tag:

```sh
git push origin main
task release:check && git push origin vX.Y.Z
```

`task release:check` waits for the run it starts and fails unless that run
passes.  It needs `GH_TOKEN` in the environment and `gh` 2.87 or later.
`task release:check:no-wait` starts the run and returns at once.

The tag push runs `.github/workflows/release.yaml`: it checks the tag
against `pyproject.toml`, runs the tests on Linux and macOS, drafts a
GitHub release, signs attestations and publishes to PyPI.  Only tags of
the form `vX.Y.Z` or `vX.Y.Z-rcN` start it.  Its build half is
`release-build.yaml` and its macOS half `test-macos.yaml`; both are also
run by `release-check.yaml`, by hand only, publishing nothing and skipping
only the tag comparison.  Green CI is not enough on its own: the
runner image and the Python that `setup-python` picks change between
releases with no commit here.  v0.2.0 failed that way, on a Python newer
than any `gnureadline` wheel.  `task release:check -- REF` checks another
branch.  GitHub only offers manual runs for workflows on the default
branch.

## Checking the attestations

Each file on PyPI should carry a [PEP 740](https://peps.python.org/pep-0740/)
attestation that this repository's release workflow published it.  The dry
run cannot test the signing, so look after a release:

```sh
curl -fsS -H 'Accept: application/vnd.pypi.simple.v1+json' \
  https://pypi.org/simple/mcp-test-driver/ | jq -r '.files[] | [.filename, .provenance] | @tsv'
```

Both files of the new version should have a URL.  Releases up to v0.3.1
have none.

## Releasing without the macOS tests

Publishing waits for the macOS tests, and a failure stops it.  When they
fail for a reason that should not hold up the release, or GitHub has no
macOS runner to offer, release the same tag again without them:

```sh
gh run cancel RUN_ID    # only if the tag's run is still waiting for a runner
gh workflow run release.yaml --ref vX.Y.Z -f tag=vX.Y.Z -f skip-macos=true
```

A job with no runner stays queued rather than failing, and a new run for
the same tag waits for the old one, hence the cancel.  In the Actions tab
it is "Run workflow" on the release workflow, with the checkbox ticked.
The new run reuses the draft release.  Nothing skips the Linux build and
tests.
