# livery-extensions-queue

Cross-forge serial merge queue for the livery workshop. Listed as `queue` in a
workspace's `[workspace] extensions`, it adds the `fm queue.*` verbs
(`queue.tick`, `queue.watch`, `queue.status`, `queue.add`, `queue.drop`) and
the `[queue]` root contract table (`label`, `mode`, `poll-seconds`).
