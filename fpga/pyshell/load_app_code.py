
import time
import serial
import sys
import os
import subprocess
import serial_gateway as sgw
import get_usb_serial_port

#================================================================================
 
 

def loadh_by_uart(fileName,offset,ser_gw) :
  print("Loading app/image to address space over uart from file %s with offset of %x" % (fileName,offset))
  f = open(fileName,'r')
  for line in f :
    lineTokens = line.split()
    addr = int(lineTokens[0][1:],16) + offset
    data = int(lineTokens[1],16)
    ser_gw.wr_mem_by_uart(addr,data)
    while (ser_gw.serPort.inWaiting()>0) :
       ignoreRetChar = ser_gw.serPort.read(1)
      
#================================================================================

      
# MAIN

serPortName = get_usb_serial_port.get_usb_serial_port()
if (serPortName==None) :
       print("No Active USB Serial Port, Quitting\n")
       exit()          

if(len(sys.argv) < 2):
    print("Missing path to app")
    quit() 
appName  = sys.argv[1]

lnkF = open('loads\\app_src_dir_path.txt','w')
lnkF.write('..\\ddp23_pnx\\src\\ips\\pulpenix_sw\\apps\\' + appName)
lnkF.close()

app_instr_file_name = "loads/" + appName + "_instr_loadh.txt"
app_data_file_name  = "loads/" + appName + "_data_loadh.txt"

if not (os.path.exists(app_instr_file_name) and os.path.exists(app_data_file_name)) :
   print("LOAD ERROR: Can't load app, missing compilation products, quitting")
   cmd = "..\ddp23_pnx\\fpga\\setup_win.ps1 ; ddp23_clx_app load_err_msg"
   subprocess.run(["powershell", "-Command", cmd], capture_output=True)
   # os.system()
   exit()



stdioSerGate = sgw.serGate()
escSerGate = sgw.serGate()
serGW = sgw.serGateWay(serPortName,stdioSerGate,escSerGate)  

serGW.activate()

if True :          # change to False for Skipping 
   # Disable Core
   core_control_reg_state = 1 << serGW.CORE_CNTRL_SW_JTAG_SEL_BIT_IDX # Keep Asserted
   core_control_reg_state = core_control_reg_state & ~(1<<serGW.CORE_CNTRL_EN_CORE_BIT_IDX) 
   # print ("Pre-Disable write: core_control_reg_state = %s" % bin(core_control_reg_state))
   serGW.wr_mem_by_uart(serGW.CORE_CNTRL_REG_ADDR,core_control_reg_state)
   

# Load code
loadh_by_uart(app_instr_file_name,0,serGW) 
loadh_by_uart(app_data_file_name,0,serGW) 

# Notice Core release performed by pygate/pyshell

serGW.gwIterate()

while (serGW.serPort.inWaiting()>0) : # Clear pending UART communication from device
   ignoreChar = serGW.serPort.read(1) 
   serGW.gwIterate()

print("Done Loading app instr and data files, core disabled")   

quit()




 