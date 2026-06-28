import sys
sys.path.insert(1, '../ddp23_pnx/fpga/pyshell')  # relative from runspace
import pyport 
port = pyport.port()

print("")

for i in range(90,100):
   addr = i*4
   data = port.read(addr)    
   print("Reading from addr %08x , data = %08x" % (addr,data))

print("")

imem_test_addr = 0x7f40 # assuming there is no code loaded there
data = []

for i in range(3):
   addr = imem_test_addr+i*4
   orig_data = port.read(addr)   
   print("Reading from addr %08x , data = %08x" % (addr,orig_data))
   data.append(orig_data)   
print("")


for i in range(3):
   addr = imem_test_addr+i*4
   chk_data = data[i]+0x100
   port.write(addr,chk_data)
   print("Writing to addr %08x , data = %08x" % (addr,chk_data))

print("")

for i in range(3):
   addr = imem_test_addr+i*4
   chk_data = port.read(addr)    
   print("Reading from addr %08x , data = %08x" % (addr,chk_data))

print("")
    
port.disconnect
