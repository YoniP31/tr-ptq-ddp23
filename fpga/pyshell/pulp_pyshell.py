
import time
import serial
import os
import sys
import serial_gateway as sgw
import get_usb_serial_port
import time
import zmq

#================================================================================

class serGate () :

   def __init__(self):   
      self.fromPulpQue = [] 
      self.toPulpQue = []    

#---------------------------------------------------------------------------------

class fileRef :
    def __init__(self):
      self.name = None    
      self.file = None
      self.type = None
      self.atEOF = False
      

#----------------------------------------------------------

class pyShell :
      def __init__(self):
      
        self.strFromSer = ""
        self.newLine = False
        self.serPyshellCmdOn = False
        self.serRead = ''
        self.accessFileIdx = -1
        self.serPyshellCmdIdx = 0 
        self.masterAccessActive = False
        self.socFgetHexF_load_done = 0
        self.socFgetHexF_byte_count = 0
        self.ddr_load_t0 = None          # wall-clock start of the current DDR file load
        self.ddr_load_total_time = 0.0   # sum of all completed loads' durations this run
        self.ddr_load_last_pct_logged = -1   # last whole-percent we emitted a newline-logged line for


      
      def pyShIterate(self,numItr) :

        for i in range(numItr) : # Iterate mumItr times
                                    
            # Parse serial from Pulp
                       
            if not (self.newLine) :
                      
                len_stdioSerGate_fromPulpQue =  len(stdioSerGate.fromPulpQue)
                if len_stdioSerGate_fromPulpQue == 0 :
                   continue
                else:
                   for i in range(len_stdioSerGate_fromPulpQue) : 
                      self.serRead = stdioSerGate.fromPulpQue.pop(0)                                                
                      if self.serRead <=127 :  # ignore escapes  
                        c = chr(self.serRead)                            
                        self.strFromSer += c  
                        self.newLine = (c=='\n')
                        if self.newLine :
                          break
                        self.serReady = (self.strFromSer=="Ready> ")
                        self.serPyshellCmdIdx = (self.strFromSer.find("$pyshell"))
                        self.serPyshellCmdOn = self.serPyshellCmdIdx>-1 
                      else :
                        print("Pyshell : WARNING: found non ascii stdioSerGate.fromPulpQue.pop(0) = %x" % self.serRead)
                      
            else :  
                if (self.masterAccessActive and self.newLine) : # return control to menu upon master access response return                
                      stdioSerGate.toPulpQue.extend("\n".encode())
                      self.masterAccessActive = False                                  
            
                if self.serPyshellCmdOn :                   
                     if  (self.serPyshellCmdIdx>0) : 
                       self.pyShellCmdStr = self.strFromSer[self.serPyshellCmdIdx:]              
                       self.strFromSer =  self.strFromSer[:self.serPyshellCmdIdx] 
                     else :
                       self.pyShellCmdStr = self.strFromSer                       
                       
                if (not  self.serPyshellCmdOn) or (self.serPyshellCmdOn and (self.serPyshellCmdIdx>0)) :
                
                    if (self.accessFileIdx<0) : 
                      print("%s" % self.strFromSer ,end='') 
                    else : 
                      fileIdxList[self.accessFileIdx].file.write("%s" %(self.strFromSer))
                             
                if self.serPyshellCmdOn :
                    exPyshell(self.pyShellCmdStr)
                    self.serPyshellCmdOn = False
                                                  
                self.newLine = False
                self.serPyshellCmdOn = False
                self.serRead = '' 
                self.strFromSer=""
                       
# --------------------------------------------------------------------------------

def quitApp() :
 print("\npyshell: Quitting Application upon quitApp() message received over UART") 
 quit()
 
# --------------------------------------------------------------------------------

def chkPseudSoftLnk(file_name) :

  # support pseudo soft link to app_src_dir mostly for windows 
  # where on the fly soft link is a pain requiring administrator permission 

  app_src_dir_subStrIdx = file_name.find('app_src_dir') 
  if (app_src_dir_subStrIdx==-1) :
     return file_name
     
  linkInfoFile = open('loads\\app_src_dir_path.txt','r') 
  for line in linkInfoFile :
    for tok in line.split() :
      if len(tok) !=0 : 
        endOfAppPathIdx = max( file_name.rfind('\\') , file_name.rfind('/') ) 
        lnkFileName = tok + '\\' + file_name[endOfAppPathIdx+1:]
        break      
  linkInfoFile.close()
  return lnkFileName

#----------------------------------------------------------------------------------

def openFile(file_name,type) :
 
  file_name = chkPseudSoftLnk(file_name)
 
  f = open(file_name,type)
  fileEntry = fileRef()
  fileEntry.name = file_name
  fileEntry.file = f
  fileEntry.type = type
  fileEntry.atEOF = False   
  fileIdxList.append(fileEntry)
  fileIdx = len(fileIdxList)-1
  print("pyshell: Opening file %s of type %c , file Index is %d" % (file_name,type,fileIdx))
  return (fileIdx)

#--------------------------------------------------------

def closeFile(fileIdx) :
  fileName = fileIdxList[fileIdx].file.name
  fileIdxList[fileIdx].file.close()
  print("pyshell: Closing file %s, file Index is %d" % (fileName,fileIdx))
  return (1)

#--------------------------------------------------------

def accessFile(fileIdx) :
  # global accessFileIdx  
  pySh.accessFileIdx = fileIdx ;
  return 1

#--------------------------------------------------------
def isStrDelimiter(c) :
        return (ord(c) <= 0x20) or (ord(c)==127) # any thing other than visible charterers
        
#--------------------------------------------------------

def fgets(fileIdx) :
    # Check if an active program is accessing a file
    if (fileIdx>=0) :
     if (fileIdxList[fileIdx].type=='r') :
        str_on = False
        str_buf = "" # prevent uninitialized debug prints
        isEOF = fileIdxList[fileIdx].atEOF
        if isEOF :
          stdioSerGate.toPulpQue.extend(bytearray([0xFF]))
          return 1
		        
        while not (isEOF) : 
            c =  fileIdxList[fileIdx].file.read(1)             
            isEOF = (c=='')
            fileIdxList[fileIdx].atEOF = isEOF
            if isEOF :
              stdioSerGate.toPulpQue.extend(bytearray([0xFF]))
              return 1
            if isStrDelimiter(c) :	 # white char
              if (str_on) :
                 str_buf += ""   # close the string               
                 break
            else :           # Non 'white' char.          
              str_on = True
              str_buf += c	
        stdioSerGate.toPulpQue.extend(str_buf.encode())
        return 0

#------------------------------------------------------------------

def fgetln(fileIdx) :

    if (fileIdx>=0) :
     if (fileIdxList[fileIdx].type=='r') :
        isEOF = fileIdxList[fileIdx].atEOF
        if isEOF :       
          stdioSerGate.toPulpQue.extend(bytearray([0xFF]))
          return 1
		                                               
        line  = fileIdxList[fileIdx].file.readline()      
        isEOF = (len(line)==0)
        
        if isEOF :               
          fileIdxList[fileIdx].atEOF = isEOF
          stdioSerGate.toPulpQue.extend(bytearray([0xFF]))            
          stdioSerGate.toPulpQue.extend(bytearray([0])) # ??? Patch to match with simulation extra byte

        else :
          stdioSerGate.toPulpQue.extend(line.encode())                 
          stdioSerGate.toPulpQue.extend(bytearray([0]))
 
        return -1 # no execution returned val other than transmitting the line string.

#---------------------------------------------------------------------------------------

def fgetHexF(fileIdx, num_bytes) :

    # print("PYSHELL DBG: Requested to deliver %d bytes from file  index %d" % ( num_bytes,fileIdx))
    
    byteCount=0 

    while (True) :
        
           if (byteCount==num_bytes) :
             break              
           line = fileIdxList[fileIdx].file.readline()
           if len(line)==0 : 
             break           
            
           if '#' in line : # ignore comment
             line = line[:line.find('#')]
           
           for hexStr in line.split() :   

               if len(hexStr) > 2 :
                  print("PYSHELL Error fgetHexF can read only byte values 0 to ff ; got hex value string %s ; quitting" % hexStr)
                  exit()     

               if len(hexStr)==1 : # add single digit leading zero
                   hexStr = '0' + hexStr
                   
               # print("PYSHELL DBG: hexStr = %s" %  hexStr)               
               stdioSerGate.toPulpQue.extend(hexStr.encode())
               byteCount=byteCount+1
               if (byteCount==num_bytes) :
                 break
                    
    stdioSerGate.toPulpQue.extend(bytearray([0xFF]))   # indicate EOF/Delivery
    return -1
   
#------------------------------------------------------------------------------------------

def _fmt_hms(seconds) :
    seconds = int(seconds)
    return "%d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)

def _render_load_bar(frac, done_bytes, total_bytes, elapsed, width=40) :
    # In-place single-line progress bar (carriage return) for interactive use.
    if   frac < 0.0 : frac = 0.0
    elif frac > 1.0 : frac = 1.0
    filled = int(width * frac)
    bar = '#' * filled + '.' * (width - filled)
    eta = (elapsed * (1.0 - frac) / frac) if frac > 0.01 else 0.0
    sys.stdout.write("\rDDR weight load [%s] %5.1f%%  (%.1f/%.1f MB)  %s elapsed  ETA %s "
                     % (bar, frac * 100.0, done_bytes / 1e6, total_bytes / 1e6,
                        _fmt_hms(elapsed), _fmt_hms(eta)))
    sys.stdout.flush()

    # Also emit a plain newline-terminated line every 5% -- \r in-place updates
    # collapse into one unreadable blob when captured non-interactively (e.g.
    # subprocess.run(capture_output=True) writing straight to a log file, as
    # run_accuracy_batch.py does), so this is the only progress visible there.
    pct = int(frac * 100.0)
    step = (pct // 5) * 5
    if step != pySh.ddr_load_last_pct_logged :
        pySh.ddr_load_last_pct_logged = step
        print("[DDR LOAD] %5.1f%%  (%.1f/%.1f MB)  %s elapsed  ETA %s"
              % (frac * 100.0, done_bytes / 1e6, total_bytes / 1e6,
                 _fmt_hms(elapsed), _fmt_hms(eta)))
        sys.stdout.flush()

#------------------------------------------------------------------------------------------

def socStartFgetHexF(file_id, num_bytes , buf_addr) :

    # print("PYSHELL: Requested to deliver %d bytes from file %s" % (num_bytes,fileIdxList[file_id].name)) ;
  
    pySh.socFgetHexF_load_done = 0 
    pySh.socFgetHexF_byte_count = 0    
    byteAddr = buf_addr  

    # UART apparently does not write directly to TCM, need to map to xbox APB base

    XBOX_APB_BASE_ADDR = 0x1A400000 
    XBOX_TCM_BASE_ADDR = 0x00200000 

    if (byteAddr >= XBOX_TCM_BASE_ADDR) and (byteAddr < XBOX_TCM_BASE_ADDR+(8*1024)) :
       byteAddr  = XBOX_APB_BASE_ADDR + (byteAddr-XBOX_TCM_BASE_ADDR)  
    
    while (True) :
           
           if (pySh.socFgetHexF_byte_count==num_bytes) :
             break              
           line = fileIdxList[file_id].file.readline()
                      
           if len(line)==0 : 
             break  

           if '#' in line : # ignore comment
             line = line[:line.find('#')]
           
           lineVals = line.split()
           lineVals_len = len(lineVals)
           for i in range(lineVals_len) :       
               lineVals[i] = int('0x'+lineVals[i],16) 
           
           lineValIdx = 0   
  
           while (lineValIdx!=lineVals_len) : 

             left_in_line = lineVals_len - lineValIdx
             if (left_in_line>=4) and ((byteAddr%4)==0) :
                 data_word = lineVals[lineValIdx] + (lineVals[lineValIdx+1]<<8) + (lineVals[lineValIdx+2]<<16) + (lineVals[lineValIdx+3]<<24)
                                                   
                 serGW.wr_mem_by_uart(byteAddr,data_word)
                 
                 # print('PY DBG: byteAddr=%08x ; data_word=%08x' % (byteAddr,data_word))
                 
                 lineValIdx = lineValIdx+4
                 pySh.socFgetHexF_byte_count=pySh.socFgetHexF_byte_count+4
                 byteAddr = byteAddr+4 ;
                                  
             else :
                val = lineVals[lineValIdx]
                lineValIdx = lineValIdx+1              
                
                # update mem Byte with read modify write(should be optimized into word writes + only smart/end alignment handling wit rd-mod-wr!!!)
                ramAddr = byteAddr - (byteAddr%4)  # TODO write words and use this int(byteAddr//4) ;
                data_word = serGW.rd_mem_by_uart(ramAddr)             
                data_word = (data_word & ~(0xff <<(8*(byteAddr%4)))) | (val<<(8*(byteAddr%4)))
                
                # print('DBG: ramAddr=%08x ; data_word=%08x' % (ramAddr,data_word))
                
                serGW.wr_mem_by_uart(ramAddr,data_word)
                  
                pySh.socFgetHexF_byte_count=pySh.socFgetHexF_byte_count+1
                byteAddr = byteAddr+1             
                
                if (pySh.socFgetHexF_byte_count==num_bytes) :
                 break

    # Redraw the single-line progress bar from the true file read position, so
    # it reflects overall progress across all chunks (this fn is called once per
    # 256 B chunk).  A newline is emitted only once the whole file is delivered.
    try :
        if pySh.ddr_load_t0 is None :
            pySh.ddr_load_t0 = time.time()
        fsize = os.path.getsize(fileIdxList[file_id].file.name)
        fpos  = fileIdxList[file_id].file.tell()
        _render_load_bar(fpos / fsize if fsize else 1.0, fpos, fsize,
                         time.time() - pySh.ddr_load_t0)
        if fpos >= fsize :
            sys.stdout.write("\n")
            sys.stdout.flush()
            print("[DDR LOAD] 100.0%%  (%.1f MB) complete" % (fsize / 1e6))
            sys.stdout.flush()
            # This load's wall-clock time doesn't count against the overall
            # TIME_LIMIT_SECONDS budget (see the main loop below) -- a full
            # weight reload (~15-20 min) would otherwise exceed a timeout
            # sized for inference alone and get killed mid-load, forcing a
            # retry that never makes progress (see docs/known_issues.md).
            pySh.ddr_load_total_time += time.time() - pySh.ddr_load_t0
            pySh.ddr_load_t0 = None   # reset for the next load
            pySh.ddr_load_last_pct_logged = -1
    except Exception :
        pass
    pySh.socFgetHexF_load_done = 1 ;
    return -1
                                         
# --------------------------------------------------------------------------------------------------

def socCheckFgetHexF() : 
   if (pySh.socFgetHexF_load_done==1) :
       soc_load_byte_cnt_str = "%x" % pySh.socFgetHexF_byte_count
       stdioSerGate.toPulpQue.extend(soc_load_byte_cnt_str.encode())
   stdioSerGate.toPulpQue.extend(bytearray([0xFF])) # done
   return -1

#------------------------------------------------------------------------------------------


def exPyshell(strFromSer) :
  global cmdRetVal
  i = 0
  while strFromSer[i]==' ' : # go to first non blank char
     i=i+1
  while strFromSer[i]!=' ' : # go to first blank char
     i=i+1 
  while strFromSer[i]==' ' : # go to first non-blank char
     i=i+1  
  cmdStr = strFromSer[i:]
  fullCmdStr = "global cmdRetVal ; cmdRetVal="+cmdStr
   
  exec(fullCmdStr)
  if (cmdRetVal!=-1) :
   stdioSerGate.toPulpQue.extend(bytearray([cmdRetVal]))
 
#---------------------------------------------------------------------

def loadh_by_uart(fileName,offset) :
  print("Loading app/image to address space over uart from file %s with offset of %x" % (fileName,offset))
  f = open(fileName,'r')
  for line in f :
    lineTokens = line.split()
    addr = int(lineTokens[0][1:],16) + offset
    data = int(lineTokens[1],16) 
    serGW.wr_mem_by_uart(addr,data)
    while (ser.inWaiting()>0) :
       ignoreRetChar = self.serPort.read(1)

#----------------------------------------------------------------------

def sysCall(sysCmdStr) :

  cmdStr = '\"'
  for token in sysCmdStr.split() :
    cmdStr = cmdStr + ' ' + chkPseudSoftLnk(token) # in-case command token is a pseudo soft linked file name
  cmdStr = cmdStr + '\"'
  print("Pyshell executing system call %s" % cmdStr)
  os.system(cmdStr)
  return -1
  
#==============================================================================
               
# MAIN

noReset=False

# DDP23 Assuming always noReset False (Auto reset applied)
# if len(sys.argv)>=2:
#  if (sys.argv[1]=="norst") :
#    noReset = True
#    print ("NO RESET APPLIED")

# Using sys.argv[1] for optional time-out parameter

TIME_LIMIT_SECONDS = 600
if len(sys.argv)>=2:
   TIME_LIMIT_SECONDS = float(sys.argv[1])

print ("Applying Execution Time-Out limit of %.3f seconds" % TIME_LIMIT_SECONDS)



fileIdxList = []

stdioSerGate = serGate()
escSerGate = serGate()

serPortName = get_usb_serial_port.get_usb_serial_port()
if (serPortName==None) :
       print("No Active USB Serial Port, Quitting\n")
       exit()   

# setup ZMQ socket access to remote python
zmq_context = zmq.Context()
zmq_socket = zmq_context.socket(zmq.REP)
zmq_socket.bind("tcp://*:5555")
  
serGW = sgw.serGateWay(serPortName,stdioSerGate,escSerGate) 
serGW.activate()
pySh = pyShell()

#==============================================================================

# clear leftover communication from device
serGW.gwIterate()
while (serGW.serPort.inWaiting()>0) :
   ignoreChar = serGW.serPort.read(1)
   serGW.gwIterate()
   
     
print("Jumping to reset address 0x80")
print("\nIncase of no response press the hard RESET button on the FPGA Board\n")

if not noReset :

   # Enable core and trigger SW Reset pulse
   core_control_reg_state = 1 << serGW.CORE_CNTRL_SW_JTAG_SEL_BIT_IDX # Keep Asserted
   core_control_reg_state = core_control_reg_state | (1<<serGW.CORE_CNTRL_EN_CORE_BIT_IDX) | (1<<serGW.CORE_CNTRL_SW_RST_BIT_IDX) 
   # print ("Enable core and trigger SW Reset pulse, writing: core_control_reg_state = %s" % bin(core_control_reg_state))
   serGW.wr_mem_by_uart(serGW.CORE_CNTRL_REG_ADDR,core_control_reg_state)
 
#---------------------------------------------------------------------------------------

start_time = time.time()

while (True) :

   # DDR weight/image loads don't count against the timeout -- a full weight
   # reload can take much longer than TIME_LIMIT_SECONDS is sized for
   # (inference time), and killing it mid-load just forces an endless retry
   # loop that never finishes loading. Exclude both completed loads
   # (ddr_load_total_time) and any load currently in progress.
   ddr_excluded = pySh.ddr_load_total_time
   if pySh.ddr_load_t0 is not None :
     ddr_excluded += time.time() - pySh.ddr_load_t0
   elapsed_excl_ddr = (time.time()-start_time) - ddr_excluded

   if elapsed_excl_ddr > TIME_LIMIT_SECONDS :
     print("\n\n ERROR: Execution exceeded time-limit %.3f seconds (excluding %.1fs of DDR loads)"
           % (TIME_LIMIT_SECONDS, ddr_excluded))
     print(" Check program or adjust time-limit\n\n")
     exit()

   pySh.pyShIterate(1)
   serGW.gwIterate() 
      
   # Check remote python messages
   try:
        #check for a message, this will not block   
        message = zmq_socket.recv(flags=zmq.NOBLOCK) 

   except zmq.Again as e:
        continue
        
   #print("Received request: %s" % str(message)) # --- uncomment for debug only
                        
   if (message[0]==ord('R')) :  # READ access
     addr = 0          
     for b in message[1:5] :
       addr = addr*256 + b         
     zmqRetData = serGW.rd_mem_by_uart(addr)
               
     retByteList = [None] * 4
     
     retByteList[0] = ( zmqRetData >> 24 ) & 0xff;
     retByteList[1] = ( zmqRetData >> 16 ) & 0xff;
     retByteList[2] = ( zmqRetData >> 8  ) & 0xff;
     retByteList[3] =   zmqRetData         & 0xff; 
     
     zmq_socket.send(bytearray(retByteList))   #  Send reply back to client
     # print("PyPort request: read addr %08x -> returned value %08x" %(addr,zmqRetData)) # uncomment per verbosity 
        
     
   elif (message[0]==ord('W')) :  # WRITE access
     addr = 0          
     for b in message[1:5] :
       addr = addr*256 + b         
 
     data = 0          
     for b in message[5:9] :
       data = data*256 + b         
     # print("PyPort request: write data %08x to addr %08x" % (data,addr)) # --- uncomment for debug only
     
     serGW.wr_mem_by_uart(addr,data)
                            
     zmq_socket.send(bytearray([0]))   #  Send dummy reply back to client 

#==============================================================================
      
  