# livery-workshop-e2e

Self-testing end-to-end loop (`fm ci.e2e`, driven through `livery-lodge`)
and scale bench (`fm ci.scale`) for the livery monorepo, and a comparison of
the two strongrooms (`fm ci.fitness`). Shipped as a
separate unpublished distribution so consumer installations of
`livery-workshop` never carry the self-testing loop.

## Compare the two strongrooms

`fm ci.fitness` measures the Rust strongroom beside the pure Python one, with
what our tools ask of them: save a compiler, place it in a folder, read a tool
index over HTTP, and keep proof records. It prints the time and the memory of
each event for both. It gives no verdict. It fails when an event breaks or
returns wrong bytes.

```sh
fm ci.fitness                     # every event, ten runs per side
fm ci.fitness --event=place       # one event
fm ci.fitness --at=/Volumes/disk  # on another disk
```

The command builds an optimised Rust side of its own, and does not use the one in
the environment of the workspace.
Close other programs first: the two sides take turns, but a busy machine makes
the spread larger.
