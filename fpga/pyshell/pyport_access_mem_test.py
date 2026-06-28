import sys
sys.path.insert(1, '../ddp23_pnx/fpga/pyshell')  # relative from runspace
import pyport 
port = pyport.port()


NUM_K_INST_MEM = 256

print("Testing access to %dKB Instruction memory space (first and last per 1K samples" % NUM_K_INST_MEM)
print("Skipping first 32K to let background program run")



# Writing all
for i in range(32,NUM_K_INST_MEM):
   addr = 1024*i
   data = (~addr) & 0xffffffff   
   port.write(addr,data)    
   addr = (1024*(i+1))-4
   data = (~addr) & 0xffffffff   
   port.write(addr,data)    

# Reading and checking all
instr_mem_test_pass = True
for i in range(32,NUM_K_INST_MEM):
   addr = 1024*i
   expected_data = (~addr) & 0xffffffff   
   data = port.read(addr) 
   if  data != expected_data :
      print("ERROR on addr=0x%x (dec: %d), expected_data = 0x%x , actual_data = 0x%x" %(addr,addr,expected_data,data))
      instr_mem_test_pass = False
      break

   addr = (1024*(i+1))-4
   expected_data = (~addr) & 0xffffffff   
   data = port.read(addr) 
   if  data != expected_data :
      print("ERROR on addr=0x%x (dec: %d), expected_data = 0x%x , actual_data = 0x%x" %(addr,addr,expected_data,data))
      instr_mem_test_pass = False
      break
   
if  instr_mem_test_pass :
  print("INSTR MEM TEST - OK")


    
port.disconnect

