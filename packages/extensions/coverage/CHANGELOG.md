# Changelog

## [0.1.0] - 2026-12-03

### Added

- Unify step inputs over named sets, categories, and channels by @willemkokke

### Fixed

- A sharded leg reads CI's record under its checkout's committer time by @willemkokke
- The repository moves to the liveryhq organization, and its site and tool index to livery.willem.net ([#1861](https://github.com/liveryhq/livery/pull/1861)) by @willemkokke
- Bound sharded coverage.leg record reads by checkout_time by @willemkokke

### Changed

- The durations row and the shard record name items by @willemkokke
- The moved extensions' coverage floors go back to 100 by @willemkokke
- A store test's read fails with its reason, never as an absent ref by @willemkokke
- Pin gate record, verified record, stamp, leg_plan and coverage union properties by @willemkokke
- Isolate CI env in test_coverage_union_pins for release venvs by @willemkokke

## [0.0.0] - 2026-10-17

### Added

- Fm submit --every-runner labels a pull request ci:every-runner so the gate runs every runner for it, the forge adds labels to a pull request on every backend and refuses an unknown one by name, the gate workflow runs on labeled and its legs job picks the full matrix while the label is there, the repository configuration creates the label, and the coverage union expects every leg from a labelled pull request by @willemkokke
- The coverage union carries a reading at a file's earlier content across the change, keeping it at the lines the change left in place and dropping the rest by name, and livery.git reads a blob by its id by @willemkokke
- A shard runs its share of the tests by @willemkokke
- The gate job folds a platform's shards by @willemkokke
- A pull request's check legs default to the first runner the contract names by @willemkokke
- Every job of a point without a gate job records the run's row by @willemkokke
- The loop runs its check leg as two shards by @willemkokke

### Fixed

- Read the verified record per platform leg: a check leg skips only on a full row naming its own leg, and the stamp names the legs' labels by @willemkokke
- A check leg and the gate job fetch the coverage records of the bases they read by @willemkokke
- The shard record names its suites by @willemkokke

### Changed

- The coverage extension leaves the workshop wheel for its own distribution, livery-extensions-coverage, taking Pygments with it by @willemkokke
- The conan extension leaves the workshop wheel for its own distribution, livery-extensions-conan by @willemkokke
- Python leaves the workshop wheel, which now ships the base alone by @willemkokke

