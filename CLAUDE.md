# Working on this repo

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org), for pull request titles too.
release-please works out the next version and the changelog from them.

- `feat:` for something new, and `fix:` for a bug. These make a release.
- `docs:`, `test:`, `ci:`, `refactor:` or `chore:` for the rest, which don't.
- Add `!`, as in `feat!:`, if people will have to change something.

Squash-merge pull requests, so that the title becomes the commit on `main`. CI checks it.

Don't change version numbers or `CHANGELOG.md` by hand. release-please does that.
