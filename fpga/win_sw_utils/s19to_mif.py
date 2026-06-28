import sys
import math


###############################################################################
# Read s19 file and put data bytes into a dictionary
###############################################################################
def s19_parse(filename, s19_dict, imem_start,imem_max, dmem_start,dmem_max):
    s19_file = open(filename, 'r')
    
    max_imem_addr = 0
    max_dmem_addr = 0
    
    for line in s19_file:
        rec_field = line[:2]
        prefix    = line[:4]

        if rec_field == "S0" or prefix == "S009" or prefix == "S505" or prefix == "S705" or prefix == "S017" or prefix == "S804" or line == "":
            continue

        data = line[-5:-3] # extract data byte
        #print(data) 
        str_addr = line[4:-5]

        addr = int("0x%s" % str_addr, 0)
        
        # if (addr==0x1000004):
        #   print("TMP DBG parse addr==0x08%x" % addr)
                  
        s19_dict[addr] = data
        
        if (addr>=imem_start) and (addr<=imem_max) and (addr > max_imem_addr) :
           max_imem_addr = addr

        elif (addr>=dmem_start) and (addr<=dmem_max) and (addr > max_dmem_addr) :
           max_dmem_addr = addr

    s19_file.close()
    return (max_imem_addr, max_dmem_addr)

###############################################################################
# arrange bytes in words
###############################################################################
def bytes_to_words(byte_dict, word_dict):
    for addr in byte_dict:
        wordaddr = addr >> 2
        data = "00000000"

        if wordaddr in word_dict:
            data = word_dict[wordaddr]

        byte = addr % 4
        byte0 = data[0:2]
        byte1 = data[2:4]
        byte2 = data[4:6]
        byte3 = data[6:8]
        new   = byte_dict[addr]

        if byte == 0:
            data = "%s%s%s%s" % (byte0, byte1, byte2, new)
        elif byte == 1:
            data = "%s%s%s%s" % (byte0, byte1, new,   byte3)
        elif byte == 2:
            data = "%s%s%s%s" % (byte0, new,   byte2, byte3)
        elif byte == 3:
            data = "%s%s%s%s" % (new,   byte1, byte2, byte3)

        word_dict[wordaddr] = data

###############################################################################
# Start of file
###############################################################################
if(len(sys.argv) < 4):
    print ("Usage s19to_loadh.py FILENAME instr_start_addr data_start_addr")
    quit()

imeme_ram_size  = (8192*2)/4 # in lines (128 bit)
imeme_start     = int(sys.argv[2],0)
imeme_max       = imeme_start + imeme_ram_size*16 - 1

dmem_ram_size = 8192*2 # in words (32 bit)
dmem_start     = int(sys.argv[3],0)
dmem_max       = dmem_start + dmem_ram_size*4 - 1


###############################################################################
# Parse s19 file
###############################################################################
s19_dict = {}
mif_dict = {}

(max_imem_addr, max_dmem_addr) = s19_parse(sys.argv[1], s19_dict,imeme_start, imeme_max, dmem_start, dmem_max)

bytes_to_words(s19_dict, mif_dict)


# 32b word align address

imem_ram_start = imeme_start    >> 2
imem_ram_end   =  max_imem_addr >> 2

dmem_ram_start = dmem_start    >> 2
dmem_ram_end   = max_dmem_addr >> 2

###############################################################################
# open files
###############################################################################


dmemFile = open("app_data32.mif", 'w')
dmemFile.write("DEPTH = %d; -- The size of memory in words\n" % (dmem_ram_end-dmem_ram_start+1))
dmemFile.write("WIDTH = 32;          -- The size of data in bits\n")
dmemFile.write("ADDRESS_RADIX = HEX; -- The radix for address values\n")
dmemFile.write("DATA_RADIX = HEX;    -- The radix for data v\n")
dmemFile.write("CONTENT              -- start of (address : data pairs\n")
dmemFile.write("\nBEGIN\n")

instrFile  = open("app_instr128.mif",'w')
instrFile.write("DEPTH = %d; -- The size of memory in words\n" % (4*(imem_ram_end//4)-imem_ram_start+4))
instrFile.write("WIDTH = 128;         -- The size of data in bits\n")
instrFile.write("ADDRESS_RADIX = HEX; -- The radix for address values\n")
instrFile.write("DATA_RADIX = HEX;    -- The radix for data v\n")
instrFile.write("CONTENT              -- start of (address : data pairs\n")
instrFile.write("\nBEGIN\n")

###############################################################################
# write the mif files
###############################################################################
# imeme address range
for addr in range(imem_ram_start,imem_ram_end+1,4) :
    data0 = mif_dict[addr]
    data1 = mif_dict[addr+1] if (addr+1) <= imem_ram_end  else "00000000"
    data2 = mif_dict[addr+2] if (addr+2) <= imem_ram_end  else "00000000"
    data3 = mif_dict[addr+3] if (addr+3) <= imem_ram_end  else "00000000" 
    instrFile.write("%08X: %s%s%s%s;\n" % ((addr-imem_ram_start)//4, data3,data2,data1,data0)) 

    # dmem address range
for addr in range(dmem_ram_start,dmem_ram_end+1) :
    if addr in mif_dict.keys():
        data = mif_dict[addr]
        #print("TMP DBG: addr=%08X , dmem_ram_start=%08X , dmem_ram_end=%08X" % (addr,dmem_ram_start,dmem_ram_end))
        dmemFile.write("%08X: %s;\n" % (addr-dmem_ram_start, data)) 
    else :
        dmemFile.write("%08X: %s;\n" % (addr-dmem_ram_start,"00000000")) 
        
###############################################################################
# close all files
###############################################################################

dmemFile.write("\nEND;\n\n")
dmemFile.close()

instrFile.write("\nEND;\n\n")
instrFile.close()

