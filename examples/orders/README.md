# Example project: orders

A complete project as `harness init` creates it, minus the workflows and docs:
- `harness.yaml`: settings
- `contracts/orders.yaml`: the contract
- `plans/`: the plan lock
- `bundle/`: the rendered Asset Bundle

Try the harness on it without any setup:

```bash
uvx data-contract-harness --root examples/orders validate
uvx data-contract-harness --root examples/orders build
```

This repository's integration test deploys it to the maintainers' Databricks workspace on every
pull request from this repository's branches.
