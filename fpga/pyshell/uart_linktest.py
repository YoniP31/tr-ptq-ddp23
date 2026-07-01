# UART escape-channel link test.
#
# Decides whether garbage during a DDR/app load is a broken physical UART link
# or a healthy link with the core spewing uninitialised code.  It disables the
# core, then writes known values over the escape (memory-access) channel and
# reads them back.
#
#   Clean round-trip  -> UART link + control path are GOOD  => core/enable issue.
#   Timeout / mismatch-> UART link itself is broken         => physical/cable.
#
# Run (from the runspace, after setup_win.ps1):
#   python ..\ddp23_pnx\fpga\pyshell\uart_linktest.py

import sys
import time
import serial_gateway as sgw
import get_usb_serial_port


def read_word(gw, addr, timeout=2.0):
    """Like gw.rd_mem_by_uart but bounded, so a dead link can't hang us."""
    gw.escSerGate.toPulpQue.append(sgw.SU_CMD_RD_WORD)
    gw.escSerGate.toPulpQue.append(addr)
    t0 = time.time()
    while len(gw.escSerGate.fromPulpQue) == 0:
        gw.gwIterate()
        if time.time() - t0 > timeout:
            return None
    return gw.escSerGate.fromPulpQue.pop(0)


def main():
    port = get_usb_serial_port.get_usb_serial_port()
    if port is None:
        print("No USB serial port found - quitting.")
        return
    print("Using serial port:", port)

    stdio = sgw.serGate()
    esc = sgw.serGate()
    gw = sgw.serGateWay(port, stdio, esc)
    gw.activate()

    # Drain any buffered power-up boot noise before we start.
    time.sleep(0.2)
    while gw.serPort.inWaiting() > 0:
        gw.serPort.read(gw.serPort.inWaiting())
        time.sleep(0.05)

    # 1) Disable the core (jtag_sel=1, enable_core=0) - same as the loader does.
    ctl = (1 << gw.CORE_CNTRL_SW_JTAG_SEL_BIT_IDX)
    ctl &= ~(1 << gw.CORE_CNTRL_EN_CORE_BIT_IDX)
    gw.wr_mem_by_uart(gw.CORE_CNTRL_REG_ADDR, ctl)
    gw.gwIterate()
    time.sleep(0.1)

    # 2) Read the control register back.
    print("\n[1] GPP control reg 0x%08x  (wrote 0x%08x)" % (gw.CORE_CNTRL_REG_ADDR, ctl))
    val = read_word(gw, gw.CORE_CNTRL_REG_ADDR)
    if val is None:
        print("    readback = TIMEOUT  -> no escape-channel response (link/monitor dead)")
    else:
        print("    readback = 0x%08x  %s" % (val, "OK" if val == ctl else "MISMATCH"))

    # 3) Write + read DMEM scratch words (bit patterns that catch lane errors).
    for test_addr, test_val in ((0x00100010, 0xA5A5F00D), (0x00100014, 0x0F0F1234)):
        gw.wr_mem_by_uart(test_addr, test_val)
        gw.gwIterate()
        time.sleep(0.02)
        rb = read_word(gw, test_addr)
        if rb is None:
            print("[2] dmem[0x%08x] = TIMEOUT" % test_addr)
        else:
            print("[2] dmem[0x%08x] wrote 0x%08x  read 0x%08x  %s"
                  % (test_addr, test_val, rb, "OK" if rb == test_val else "MISMATCH"))

    print("\nInterpretation:")
    print("  all OK        -> UART + memory access work; problem is core boot/enable.")
    print("  TIMEOUT/garbage-> physical UART link problem (cable pins / TX-RX / GND).")


if __name__ == "__main__":
    main()