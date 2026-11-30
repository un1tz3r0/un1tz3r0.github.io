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
