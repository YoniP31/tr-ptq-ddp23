
XBOX Debug Guide
----------------

To invoke execution with simvisuion GUI simulation environment: 
Example:  
**ddp23_make APP=vid_cmprs GUI=true PROBE=true** 

How to locate compilation errors
----------------------------------- 
The error might be either in the C code application SW compilation or in the System-Verilog/Verilog simulator compilations. If the error is in the C complication, the ddp23_make will report the error and not proceed to the Simulator model compilation, in such case it should be easy to scroll up a bit and find the first reported error to fix.

If the error is in the simulator compilation, typically there are many  messages including expected warnings that hide the primary error, in such case the best way is to open the simulator log file and search  for the first reported error indicated by *E

The simulator log named xrun.log  is locates at a sub folder of  the sim folder with the app name for example at

sim> ls vid_cmprs/xrun.log 

which is the same location as: $PULP_ENV/../sim/vid_cmprs/xrun.log 

In both cases as a strong recommendation when you get multiple compile errors always understand and fix only the first one at a time, as the following errors might result from it and have confusing description.