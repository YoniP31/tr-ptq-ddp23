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
| [llama/handoff.md](llama/handoff.md) | spec and golden vectors for the GPU port |

## Platform

| Page | Content |
|---|---|
| [platform/setup.md](platform/setup.md) | first-time environment setup |
| [platform/build_and_run.md](platform/build_and_run.md) | build and run any app, simulation and FPGA |
| [platform/fpga_synthesis.md](platform/fpga_synthesis.md) | Quartus synthesis and board bring-up |
| [platform/known_issues.md](platform/known_issues.md) | caveats and sharp edges |

## ViT-Tiny (frozen at the paper snapshot)

| Page | Content |
|---|---|
| [vit/roadmap.md](vit/roadmap.md) | phased plan and architecture decisions |
| [vit/accuracy-findings.md](vit/accuracy-findings.md) | why INT8 ViT-Tiny failed and the validated fix |
| [vit/architecture/](vit/architecture/) | XBOX hardware stack, hardware matmul and attention |
| [vit/apps/](vit/apps/README.md) | every app: what it does and how to run it |
| [vit/iscas_paper_support/](vit/iscas_paper_support/README.md) | data behind the paper's primitive analysis |

## Elsewhere

| Where | Content |
|---|---|
| [../tools/README.md](../tools/README.md) | host-side Python: models, vector generators, weight preparation |
| [../src/ips/tr_ptq/README.md](../src/ips/tr_ptq/README.md) | accelerator RTL: architecture, verification, module reference |
| TR-PTQ repository, branch `tr-vpu_synthesis` | Genus synthesis flow and reports |
