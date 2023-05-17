
DDP23 (Digital Design Principal) course Pulpenix environment.     
Based on Enics SOC-Lab Sansa/pulpenix_tb/FPGNIX/Hamsa-DI designs.  

Getting Started guidelines for Cadence IRUN simulation users VLSI-Server/Enics  
==============================================================================

First time setup (just once)  
----------------------------

CLOUD SERVER ONLY
------------------

mkdir /data/home/$USER/ddp23  
cd  /data/home/$USER/ddp23  
git clone git@gitlab.com:udik/ddp23_pnx.git  
In case that does not work try:  
git clone  https://gitlab.com/udik/ddp23_pnx.git  
gitlab username and password might be required  

mkdir sim  
  
Edit ~/.bashrc  (This file automatically runs every time you open a terminal)  
Add this line to the end of the file:  
source /data/home/$USER/ddp23/ddp23_pnx/cloud_setup.sh  
close all terminal and open a new one to proceed.  

Enics environment ONLY
-----------------------
Open a terminal and enter following commands:  
generic  
mkdir /project/generic/users/$USER/ws/ddp23_pulpenix  
cd  /project/generic/users/$USER/ws/ddp23_pulpenix  
git clone git@gitlab.com:udik/ddp23_pnx.git  
In case that does not work try:  
git clone  https://gitlab.com/udik/ddp23_pnx.git  
gitlab username and password might be required  

mkdir sim  
 
Add this line to the end of your ~/.cshrc  
source /project/generic/users/$USER/ws/ddp23_pulpenix/ddp23_pnx/nx_setup.sh  
close all terminal and open a new one to proceed.  

Helloworld Simulation BOTH ENVIRONMENTS
-----------------------------------------

cd $PULP_ENV/../sim

Execute this:

ddp23_make APP=helloworld  

Some warnnings may show up, you may ignore them for now, eventuelly this should be displayed:  

HELLO DDP23  
--- FINISH ---  

If so you are done with the initial setup  

you may now slightly modify the C source file (e.g. personalize to hello your name):  

The C source file is located at:  

$MY_DDP23_APPS/helloworld/helloworld.c   

and re-run:

ddp23_make APP=helloworld

Your modification should be noticed in the outcome simulation print.

Running with DDR interface enabled  
------------------------------------

**Real DDR simulated, extremely slow runtime**  
ddp23_make APP=hello_ddr XRUN_FLAGS="+define+DDR_INTRFC"

**Pseudo DDR simulated, much faster runtime**  
ddp23_make APP=hello_ddr XRUN_FLAGS="+define+DDR_INTRFC+PSD_DDR"
