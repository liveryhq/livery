# livery-extensions-queue

Cross-forge serial merge queue for the workshop. A workspace turns it on by
listing the extension and optionally configuring `[queue]`:

```toml
[workspace]
extensions = ["queue"]

[queue]
label = "ci:queued"
urgent-label = "ci:urgent"
mode = "serial"
poll-seconds = 15
```

Listed, it mounts the `fm queue.*` verbs:

- `fm queue.add [pr] [--urgent]` adds the queue label (`--urgent` applies the
  urgent label ahead of normal FIFO) to a pull request (this branch's PR when
  omitted).
- `fm queue.drop [pr]` removes any queue labels from a pull request.
- `fm queue.status` lists queued pull requests in priority/label-time FIFO order
  with their current state without mutating anything.
- `fm queue.tick` runs one deterministic step of the serial merge queue: evicts
  conflicting or red entries with an explanatory comment, updates a behind-base
  head, waits on pending CI or review holds, and merges green up-to-date heads
  before advancing to the next queued PR.
- `fm queue.watch` runs `queue.tick` repeatedly on the configured poll interval
  until interrupted.
