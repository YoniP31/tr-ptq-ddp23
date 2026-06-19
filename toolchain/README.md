# RISC-V GCC Toolchain

This folder is a placeholder for the PULP RISC-V GCC toolchain. The binaries are not stored in git due to size.

## Installation

Download the pre-built toolchain from the PULP Platform releases:

```
https://github.com/pulp-platform/pulp-riscv-gnu-toolchain/releases
```

The version used in this project is **pulp-gcc-ubuntu1804-20200913** (or the equivalent CentOS 6 build for this lab environment: `pulp-gcc-centos6-20200913`).

Extract the archive so that the folder structure under `toolchain/` is:

```
toolchain/
  pulp-gcc-ubuntu1804-20200913/   (or centos6 variant)
    bin/
      riscv32-unknown-elf-gcc
      ...
```

Then update `PULP_GCC_BIN` in `nx_setup.sh` to point to the `bin/` directory:

```sh
setenv PULP_GCC_BIN $PULP_ENV/toolchain/pulp-gcc-centos6-20200913/bin
```
