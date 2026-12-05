# Documentation index

Repository: tr-ptq-ddp23. Hardware environment: ddp23_pnx. Each page starts with its scope, audience and status.

## Llama on the VPU (frozen 2026-11-21)

| Page | Content |
|---|---|
| [llama/ROADMAP.md](llama/ROADMAP.md) | final state, milestones, what was left open |
| [llama/overview.md](llama/overview.md) | goal, approach, result, where things live |
| [llama/hardware-spec.md](llama/hardware-spec.md) | commands, registers, what was built, verification, limitations |
| [llama/accuracy-study.md](llama/accuracy-study.md) | accuracy of the frozen design: leave-one-out, 3B / 8B validation, RMSNorm output range, interface precision |
| [llama/reproduce.md](llama/reproduce.md) | how to regenerate every result: commands, revisions, tools |
| [llama/synthesis-results.md](llama/synthesis-results.md) | 65 nm timing, area, power, FPGA fit |
| [llama/standalone-comparison.md](llama/standalone-comparison.md) | shared VPU against dedicated and divider-based operator blocks |
| [llama/gate-level-power.md](llama/gate-level-power.md) | netlist-simulation power and energy: VPU against dedicated blocks, matmul dot engine, cost of sharing per token |
| [llama/cycle-counts.md](llama/cycle-counts.md) | cycle counts of the firmware building blocks and a layer (RTL simulation), per-token estimate |
| [llama/literature.md](llama/literature.md) | related work (papers read) and how our numbers compare |
| [llama/firmware-workarounds.md](llama/firmware-workarounds.md) | cost of the BOS and gate-clip workarounds; revision of the 1B checkpoint |

## Platform

| Page | Content |
|---|---|
| [platform/setup.md](platform/setup.md) | first-time environment setup |
| [platform/build_and_run.md](platform/build_and_run.md) | build and run any app, simulation and FPGA |
| [platform/fpga_synthesis.md](platform/fpga_synthesis.md) | Quartus synthesis and board bring-up |
| [platform/apps.md](platform/apps.md) | every firmware app: what it does and how to run it |
| [platform/hardware_matmul.md](platform/hardware_matmul.md) | streaming matmul on the XBOX MAC array |
| [platform/host_build.md](platform/host_build.md) | the firmware on the host against a software model of the accelerator; speed numbers |
| [platform/known_issues.md](platform/known_issues.md) | caveats and sharp edges |

## Elsewhere

| Where | Content |
|---|---|
| [../tools/README.md](../tools/README.md) | host-side Python: models, study scripts, vector generators |
| [../src/ips/tr_ptq/README.md](../src/ips/tr_ptq/README.md) | accelerator RTL: architecture, verification, module reference |
| TR-PTQ repository, branch `tr-vpu_synthesis` | Genus synthesis flow and reports |
