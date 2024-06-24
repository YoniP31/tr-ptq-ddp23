
## NOT YET UPDATED TO 2024 ##



**Create Your SW application start point copy**
```
cd $PULP_ENV
git pull
cd $PULP_ENV/src/ips/pulpenix_sw/apps/
mkdir vid_cmprs
cd vid_cmprs 
cp ../vid_cmprs_ref_v2/vid_cmprs_ref_v2.c  vid_cmprs.c
cp  ../vid_cmprs_ref_v2/*.txt ./ 
```
**Create Your HW accelerator application start point copy**
```
cd $PULP_ENV/src/ips/xbox
cp xbox_xlr_vidcmp_ref.sv xbox_xlr_vidcmp.sv 
```
**Test initial simulation with out acceleration**
```
open $PULP_ENV/src/ips/pulpenix_sw/apps/vid_cmprs/vid_cmprs.c
go to line 201
and change 
 int is_xltr_enabled = 1 ; // 1: enabled ; 0: disabled
to:
 int is_xltr_enabled = 0 ; // 1: enabled ; 0: disabled
```
**Lets Simulate**
```
cd $PULP_ENV/../sim
ddp23_make APP=vid_cmprs

Take a note of the reported cycle count
"Compression took 11729 cycles"

Now go back to the C code and change baxl line 201 to:

int is_xltr_enabled = 1 ; // 1: enabled ; 0: disabled

Run again:
ddp23_make APP=vid_cmprs

Take a note of the reported cycle count
"Compression took 6961 cycles"
```
**We already Saved 40% , but we can do much better!!!**

**Simulation with simvision waves**

ddp23_make APP=vid_cmprs GUI=true PROBE=true
