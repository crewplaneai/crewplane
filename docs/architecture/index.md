# Architecture

Architecture docs are decision records and maintainer-facing design references.
User task guidance lives in the public docs sections linked from
[docs/index.md](../index.md).

## Architecture diagrams

![Crewplane architecture overview](../images/architecture/crewplane-architecture-overview.png)

<details>
<summary>Detailed workflow execution</summary>

![Crewplane workflow execution and artifact flow](../images/architecture/crewplane-architecture.png)

</details>

## Start here

- [Modular orchestration architecture](modular-orchestration-architecture.md)
- [Workspace isolation architecture](workspace-isolation.md)
  - [ADR 0016: Node-scoped Git workspace isolation](adr/0016-node-scoped-git-workspace-isolation.md)
- [UI compact dashboard](ui_compact_dashboard.md)
- [ADR 0001: Ports, adapters, and runtime integrations](adr/0001-ports-adapters-runtime-integrations.md)
- [ADR 0012: Preflight compiled runtime execution plan](adr/0012-preflight-compiled-runtime-execution-plan.md)
- [ADR 0014: Artifact-backed resume](adr/0014-artifact-backed-node-boundary-resume.md)
- [ADR 0018: Native Windows support](adr/0018-native-windows-support.md)
- [ADR 0019: Explicit plugin system](adr/0019-explicit-plugin-system.md)
- [ADR 0020: Bounded workflow iteration](adr/0020-bounded-workflow-iteration.md)
- [ADR 0021: Editable project memory and automatic learning](adr/0021-project-memory.md)

Key architectural constraints:

- Providers communicate through artifacts under `.crewplane/`, not hidden
  shared in-memory state.
- Provider integration is CLI-first.
- Runtime execution consumes compiled preflight plans.
- Workspace isolation is optional Git-backed source-tree isolation, not sandboxing.
- Adapter boundaries keep invoker, UI, and artifact implementations replaceable.
