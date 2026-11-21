# Documentation index

Repository: tr-ptq-ddp23. Hardware environment: ddp23_pnx. Each page starts with its scope, audience and status.

## Llama-3.2-1B on the VPU (current work)

| Page | Content |
|---|---|
| [llama/ROADMAP.md](llama/ROADMAP.md) | state, milestones, next steps, open decisions |
| [llama/overview.md](llama/overview.md) | goal, approach, result, where things live |
| [llama/hardware-spec.md](llama/hardware-spec.md) | commands, registers, what was built, verification, limitations |
| [llama/accuracy-study.md](llama/accuracy-study.md) | method, results, change classification, ablations, how to reproduce |
| [llama/synthesis-results.md](llama/synthesis-results.md) | timing, area, run history, how to read the reports |
| [llama/cycle-counts.md](llama/cycle-counts.md) | cycle counts of the firmware building blocks and a layer (RTL simulation), per-token estimate |
| [llama/handoff.md](llama/handoff.md) | spec, firmware dataflow and oracle files for the GPU port |
| [llama/literature.md](llama/literature.md) | related work and how our numbers compare |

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
