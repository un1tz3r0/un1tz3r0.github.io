# Roadmap

## No service can crash-loop

By default, systemd restarts a failing service for as long as it keeps failing. A service that fails on every start,
for example on a bad config key, a bad D-Bus parameter or a broken data file, then fills the journal and can fill
the root fs. That has already happened on two machines. The goal: a bad input makes sitekit degrade and say so. It
must never make sitekit spin. The bugs found so far are in [TODO.md](TODO.md).

**systemd as the last line of defense** (systemd 257 on zig; `RestartSteps` needs 254 or later)

- Every unit gets `StartLimitIntervalSec` and `StartLimitBurst`, so that after a few failures it stops in `failed`
  and doesn't keep retrying.
- Restarts back off: `RestartSec=30`, `RestartSteps`, and `RestartMaxDelaySec` of about an hour.
- `LogRateLimitIntervalSec` and `LogRateLimitBurst` on each unit, so a loop can't flood the journal before the start
  limit stops it.
- A watchdog for the daemon: `Type=notify` and `WatchdogSec`, with the main loop sending `WATCHDOG=1` (and `READY=1`
  once it starts). systemd then restarts a daemon that has hung, not just one that has exited.
- `sitekitctl verify` reports a unit that has hit its start limit or restarted recently, and `sitekitctl errors`
  shows the error that caused it.

**The daemon degrades instead of exiting**

- Only a failure at startup with no fallback, such as no config at all, exits the process. Each periodic task
  (publish, scan, probes, summaries, update check) catches its own exceptions. It logs each error once and retries
  with exponential backoff up to a cap. The other tasks keep running.
- Repeated identical errors are logged as one line with a count.
- Check inputs where they enter: config keys and values (an unknown or mistyped key gets a warning and the default),
  D-Bus arguments and replies, and the JSON files read from the site checkout (shape, not just syntax).
- `pulse-launch` stops instead of flipping between two broken releases. It also counts crashes of the confirmed
  release, not only of a pending one.

**Tests**

- One test per past incident: a bad config key, a bad D-Bus parameter, a conflicted or `null` data file, a checkout
  stuck mid-rebase. Each one must end in a warning and a running daemon, not an exit.
