# livery-extensions-benchmarks

`fm bench` measures the benchmarks of one package. It can also measure another commit on
the same machine and say what changed. It works for every benchmark tool, because an
extension per tool runs the benchmarks and hands over the results. For Rust that is
`criterion`.

```sh
# Everything the package has.
fm bench packages/acme

# One part, and in it only the benchmarks with "parse" in their name.
fm bench packages/acme --part=reader --only=parse

# A rough answer, sooner.
fm bench packages/acme --quick

# The working tree against main, and what changed.
fm bench packages/acme --base=main
```

It reports and judges nothing. It fails only when a benchmark fails or its results cannot
be read. `fm check` does not run benchmarks.

Let the machine do nothing else while it measures. Another program that is busy changes
the numbers more than most changes to the code do.

## Comparing two commits

`--base=<commit>` checks the commit out below `.workshop/`, builds both there and here,
and removes the checkout afterwards. The working tree is measured as it is, with the
changes that are not committed.

Both sides run in turns, part by part, three times each. `--rounds` changes that. The
result of a side is the middle one of its rounds. A result counts as changed when:

- the rounds of the two sides do not overlap, and
- the difference is larger than the spread between the rounds of either side.

So a small real change can stay unseen when the results vary much. More rounds do not help
against a machine that is busy.

Each side runs its own copy of the benchmarks. When a benchmark itself changed, the
comparison shows that too.

## Results as a file

`--json-to=<file>` also writes the results as JSON, with the commit, the operating system
and the processor. Compare only files from the same machine.

## Programs without a benchmark tool

A package can list programs that measure something themselves:

```toml
# packages/acme/workshop.toml
[[benchmarks.programs]]
name = "start-up"
command = ["python", "benches/start_up.py"]
```

`fm bench` runs each one in the package's directory. The program appends its results to
the file that the environment variable `WORKSHOP_BENCH_RESULTS` names, one JSON object per
line:

```json
{"name": "start with an empty cache", "metric": "time", "unit": "ns", "value": 81000000}
```

| Field | Meaning |
|---|---|
| `name` | What was measured. Two commits are compared by it, so keep it the same |
| `metric` | What kind of number it is: `time`, `memory`, `allocations` or another word |
| `unit` | `ns`, `bytes` or `count`. Another unit is printed as it is |
| `value` | The typical value, such as the median |
| `low`, `high` | The range in which the typical value lies. Both are `value` when absent |
| `samples` | How many measurements the value comes from. 1 when absent |

A benchmark program that a tool runs can write to this file as well, for what the tool
does not measure. A Rust benchmark can hand over its peak memory this way.

## Adding a benchmark tool

An extension adds a tool by answering the query `benchmarks.tools` with a
`livery.extensions.benchmarks.Tool` by the tool's name:

```toml
[for.benchmarks.queries]
"benchmarks.tools" = "acme.extensions.abacus._run:tools"
```

A `Tool` has two functions. `parts` names the parts of a package's benchmarks that can run
on their own. `run` runs one of them and returns its results. It raises `ValueError` when
a benchmark fails or its results cannot be read.
