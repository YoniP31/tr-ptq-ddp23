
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
git clone https://gitlab.com/ddp23_pnx_env/ddp23_pnx.git   
mkdir sim  
  
Edit ~/.bashrc  (This file automatically runs every time you open a terminal)  
Add this line to ~/.bashrc:  
source /data/home/$USER/ddp23/ddp23_pnx/cloud_setup.sh  
close all terminal and open a new one to proceed.  



VLSI SERVER ONLY
-----------------

mkdir /project/tsmc65/users/$USER/ws/DDP2023/ddp23_pulpenix/  
cd /project/tsmc65/users/$USER/ws/DDP2023/ddp23_pulpenix/  
git clone https://gitlab.com/ddp23_pnx_env/ddp23_pnx.git   
mkdir sim  
  
Edit ~/.bashrc  (This file automatically runs every time you open a terminal)  
Make sure it include following lines (should already have them)  
source /opt/common/bashrc  
source  ~/.aliases  
module unload INCISIV  
module load XCELIUM  
Add this line to ~/.bashrc:  
source /project/tsmc65/users/$USER/ws/DDP2023/ddp23_pulpenix/ddp23_pnx/setup.sh  
close all terminal and open a new one to proceed.  

Enics environment ONLY
-----------------------
Open a terminal and enter following commands:  
generic  
mkdir /project/generic/users/$USER/ws/ddp23_pulpenix  
cd  /project/generic/users/$USER/ws/ddp23_pulpenix  
git clone https://gitlab.com/ddp23_pnx_env/ddp23_pnx.git 
mkdir sim  
 
Add this line to your ~/.cshrc  
source /project/generic/users/$USER/ws/ddp23_pulpenix/ddp23_pnx/nx_setup.sh  
close all terminal and open a new one to proceed.  

Helloworld Simulation BOTH ENVIRONMENTS
-----------------------------------------

cd $PULP_ENV/../sim

Execute this:

ddp23_make APP=helloworld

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
