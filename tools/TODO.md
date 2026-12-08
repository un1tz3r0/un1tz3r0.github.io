# TODO

Bugs and gaps found so far. The plan behind them is the first item of [ROADMAP.md](ROADMAP.md).

## Crash loops

- **`jsonmerge` can write `null` over a data file.** `main` reads an empty side as `null`
  (`read_text() or 'null'`), and `merge` can hand it back as the result, which is written over OURS. On zig
  (2026-11-30, pulse-v1.1.4) this left `data/pulse/2026-11.json` as the 5 bytes `null`. When a side is empty or
  missing, treat it as `{}` if the other sides are objects. Otherwise exit 1 and leave git's conflict. Never write a
  result that isn't an object.
- **`publish` trusts every data file it reads.** `read_json` returns whatever parses, so a `null` month file kills the
  daemon at `doc['tz'] = …` (`TypeError`), and conflict markers kill it at `json.loads`. Check the shape of each file
  read from the site checkout. When one is bad, log one warning, skip the publish and keep sampling.
- **`sitekit-pulse.service` retries forever.** It has `Restart=on-failure` and `RestartSec=30`, with no start limit.
  zig's daemon failed 2186 times between 2026-11-23 and 2026-11-30 because pulse-v1.0.1 left the site checkout
  mid-rebase with conflict markers in `data/pulse/catalog.json`. Give every unit `manage.files` writes a start limit,
  backoff and log rate limit (see the roadmap).
- **`pulse-launch` only guards new releases.** It rolls back a pending release after 3 failed starts, but a release that
  has already confirmed its start, or the previous one it rolls back to, can still fail forever.
- Past incidents on other machines, each a service restarting thousands of times a second and filling the root fs with
  journal entries: a bad key in a config file, and a bad D-Bus parameter. Add a test for each.

## Updates

- **A release signed by a newly added key gets blocked for good.** Each machine fills `allowed_signers` from the GitHub
  account's signing keys only at install (when the file is missing, with `--trust-github`, or through `setup.sh`), and
  the updater never refreshes it. A tag signed with a key added to GitHub after that is marked bad in
  `~/.local/share/sitekit/bad` and never tried again, even once the machine trusts the key. On 2026-11-30 zig's
  `id_ed25519` was added as a second signing key, so a release tagged on zig would be blocked on every other machine.
  Before refusing a tag as untrusted, re-read the account's signing keys. Record an untrusted tag as retryable, not
  bad, and keep `bad` for releases that fail their check or don't start.
- **Removing a signing key from GitHub doesn't revoke it.** `update.trust` only ever adds lines to `allowed_signers`,
  so a key deleted from the account (lost, leaked, retired) stays trusted on every machine that had already trusted
  it, and still installs releases it signs. When the keys are re-read from GitHub, also drop the GitHub-sourced lines
  whose key is gone. That needs those lines to be told apart, and today they can't be: `setup.sh` writes them under the
  principal `release` and `sitekitctl install` under the account name (zig's file has both keys as `release`). Settle
  on one marker for keys that came from GitHub, migrate existing files to it, and give keys added by hand
  (`--trust KEY.pub`) a different one so the sync never removes them.
- **A refused release isn't reported.** zig stayed on pulse-v1.0.1 from 2026-11-16 to 2026-11-30 while 1.1.0–1.1.4
  were refused, because the key that signed them wasn't in `allowed_signers`. `sitekitctl verify` should flag a newer
  release that was refused, and say why.
