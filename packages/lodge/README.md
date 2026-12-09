# livery-lodge

Disposable named local development forge environments (lodges) for the livery
ecosystem.

Every lodge runs an isolated local forge (Gitea on the host by default) with
its own ports, runners, host-qualified credentials, and an auto-seeded
`workshop-config` repository so any livery workspace transfers into a lodge
without editing its committed `workshop.toml`.
