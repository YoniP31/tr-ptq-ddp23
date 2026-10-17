# First-time Setup Guide

Scope: one-time installation of the tr-ptq-ddp23 environment. Audience: new users. Status: current.

Follow these steps once to set up the tr-ptq-ddp23 environment on your machine. After completing this guide, your environment will be ready to build and simulate all apps in the repository.

---

## 1. Open a terminal and navigate to your workspace

**Enics lab (applicable only for Enics Labs system users):**

```csh
generic
setenv DDP23_USER_WS /project/generic/users/$USER/ws
mkdir $DDP23_USER_WS/ddp23_pulpenix
cd $DDP23_USER_WS/ddp23_pulpenix
```

**RC3 Cloud environment:**

```bash
tsmc65
export DDP23_USER_WS=/data/project/tsmc65/users/$USER/ws
mkdir $DDP23_USER_WS/ddp23_pulpenix
cd $DDP23_USER_WS/ddp23_pulpenix
```

---

## 2. Clone the repository

Clone from the course repository. The `--recurse-submodules` flag also pulls the `tr_ptq` transformer accelerator dependency automatically:

```csh
git clone --recurse-submodules git@github.com:YoniP31/tr-ptq-ddp23.git ddp23_pnx
```

If you do not have an SSH key configured for GitHub, use HTTPS instead:

```csh
git clone --recurse-submodules https://github.com/YoniP31/tr-ptq-ddp23.git ddp23_pnx
```

> **Note:** If you already cloned without `--recurse-submodules`, initialise the submodule afterwards:
> ```csh
> cd ddp23_pnx
> git submodule update --init --recursive
> ```

After cloning, create the simulation output directory:

```csh
mkdir $DDP23_USER_WS/ddp23_pulpenix/sim
```

---

## 3. Install the RISC-V GCC toolchain

The toolchain binaries are not stored in the repository. You need to download and place them manually.

### 3a. Download

Open a browser and navigate to:

```
https://buildbot.embecosm.com/job/pulp-gcc-ubuntu1804/5/artifact/pulp-gcc-ubuntu1804-20200913.tar.gz
```

If that link does not work, go to:

```
https://embecosm.com/downloads/tool-chain-downloads/#pulp-top-of-tree-compilers
```

Under **PULP top-of-tree compilers**, download the **Ubuntu 18.04 (amd64)** version of GCC.

### 3b. Extract into the toolchain folder

```csh
cd $DDP23_USER_WS/ddp23_pulpenix/ddp23_pnx/toolchain
tar -xzf ~/Downloads/pulp-gcc-ubuntu1804-20200913.tar.gz
```

After extraction, verify this path exists and is executable:

```
ws/ddp23_pulpenix/ddp23_pnx/toolchain/pulp-gcc-ubuntu1804-20200913/bin/riscv32-unknown-elf-gcc
```

Full path check:

```csh
ls $DDP23_USER_WS/ddp23_pulpenix/ddp23_pnx/toolchain/pulp-gcc-ubuntu1804-20200913/bin/riscv32-unknown-elf-gcc
```

### 3c. Verify the toolchain path in nx_setup.sh

`nx_setup.sh` already points to this location by default — no change needed:

```csh
setenv PULP_GCC_BIN $PULP_ENV/toolchain/pulp-gcc-ubuntu1804-20200913/bin
```

---

## 4. Configure your shell startup file

This step ensures the environment variables and aliases are set automatically every time you open a terminal.

**Enics users — edit `~/.cshrc`:**

```csh
code ~/.cshrc
```

Add these lines at the end:

```csh
setenv DDP23_USER_WS /project/generic/users/$USER/ws
source $DDP23_USER_WS/ddp23_pulpenix/ddp23_pnx/nx_setup.sh
```

**Cloud users — edit `~/.bashrc`:**

```bash
code ~/.bashrc
```

Add these lines at the end:

```bash
export DDP23_USER_WS=/data/project/tsmc65/users/$USER/ws
source $DDP23_USER_WS/ddp23_pulpenix/ddp23_pnx/cloud_setup.sh
```

Save, close all terminals, and open a new one before continuing.

---

## 5. Verify the setup — run the hello-world simulation

In a fresh terminal:

```csh
generic
cd $PULP_ENV/../sim
ddp23_make APP=helloworld
```

Some warnings may appear — these can be ignored. The simulation should finish with:

```
HELLO DDP24
--- FINISH ---
```

If you see this output, your setup is complete.

---

## 6. Optional — personalise the hello-world app

Edit `$MY_DDP23_APPS/helloworld/helloworld.c` (e.g. change the greeting), then
re-run from `$PULP_ENV/../sim`:

```csh
ddp23_make APP=helloworld
```

---

## Next steps

- [Build & run](build_and_run.md) — how to build/run any app, in sim and on the FPGA, with all flags.
- [Apps](../vit/apps/README.md) — what each app does.
- [FPGA synthesis & bring-up](fpga_synthesis.md) — when you have the board.

---

## Environment variables reference

After sourcing `nx_setup.sh`, the following variables are available:

| Variable | Value | Description |
|---|---|---|
| `DDP23_USER_WS` | `/project/generic/users/$USER/ws` | Root workspace directory |
| `PULP_ENV` | `$DDP23_USER_WS/ddp23_pulpenix/ddp23_pnx` | Repository root |
| `XBOX_SRC` | `$PULP_ENV/src/ips/xbox` | XBOX accelerator RTL sources |
| `MY_DDP23_APPS` | `$PULP_ENV/src/ips/pulpenix_sw/apps` | C application sources |
| `PULP_GCC_BIN` | `$PULP_ENV/toolchain/.../bin` | RISC-V GCC toolchain binaries |
| `ddp23_make` | alias | Builds and simulates an app (see Quick Start in README) |