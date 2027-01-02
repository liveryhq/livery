# livery-workshop-e2e

Internal development and self-testing plugin for the livery monorepo. Mounts
`fm ci.e2e`, `fm ci.scale` and `fm ci.fitness` on top of `livery-lodge` in
workspaces that depend on it directly, keeping consumer installations of `livery-workshop`
free of the self-testing loop.
