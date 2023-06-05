
## Utilities setup
```
 
#Cloud users:
It is recommended to a new desktop otherwise some recently installed utilities refereed below might not be available
Perform just once on any terminal:
pip3 install opencv-python3
pip3 install matplotlib
pip3 install PyQt5==5.9.2

# Both enics and cloud
cd $MY_DDP23_APPS/vid_cmprs
git pull ;# get recent updates
```
**Generate a sequence of sub frames out of the Tom & Jerry cartoon clip**  
following utility crops a sequence of sub frame from the original full video clip. The full frame size is 192 lines bu 256 rows, we can crop any sub-frame size out of it, but notice that at this stage our accelerator works on 32x32 sub-frames units.

Notice, the Tom & Jerry clip is 22 minutes long and there are 25 frames per second, in total there are about 34K full frames and each frame is composed of 48 32X32 sub frames  (=(256/32)X(192/32))  
Obviously oppose to real ASIC or FPGA emulation, in simulation we can run just a very small part of it for testing.
```
# To See utility flags run with -h for help:
python3 $PULP_ENV/clip_py_ref/video_to_frames.py -h

positional arguments:
  <app_name>        mp4 clip source file name

optional arguments:
  -h, --help        show this help message and exit
  -sfi <frequency>  Start Frame Index
  -nf <frequency>   Number of frames
  -xo <x_orig>      x origin (bottom index
  -yo <y_orig>      x origin (left index
  -xp <x_pix>       target x pixels around center
  -yp <y_pix>       target y pixels around center
  -dth <diff_th>    diff threshold
```
**Example #1: Generating full frame Images sequence:**
```
python3 $PULP_ENV/clip_py_ref/video_to_frames.py $PULP_ENV/clip_py_ref/tj_full.mp4 -sf 2000 -n 2 -xp 256 -yp 192 -dth 10
```
This will generate 2 consecutive frames starting from frame 2000 and the difference frames in between.
```
# to display the generated frames you can run eom, recently installed will be available only on a new desktop.
# use the gui '+' to zoom

eom frames/frame0.jpg
eom frames/frame1.jpg
eom frames/diff_frame1.jpg

Alternatively available only in ENICS system you may view the image by 
display -resize 512x384 frames/frame0.jpg & 
display -resize 512x384 frames/frame1.jpg &
display -resize 512x384 frames/diff_frame1.jpg &
# Remember to kill displayed images.
```

**Example #2: Generating 32x32 sub-frames sequence:**  
```
python3 $PULP_ENV/clip_py_ref/video_to_frames.py $PULP_ENV/clip_py_ref/tj_full.mp4 -sf 1990 -n 2 -xo 85 -yo 50 -xp 32 -yp 32 -dth 10

# to display the generated frames you can run eom, recently installed will be available only on a new desktop.
# use the gui '+' to zoom

eom frames/frame0.jpg
eom frames/frame1.jpg
eom frames/diff_frame1.jpg

Alternatively available only in ENICS system you may view the image by 
display -resize 300x300 frames/frame0.jpg & 
display -resize 300x300 frames/frame1.jpg &
display -resize 300x300 frames/diff_frame1.jpg &
# Remember to kill displayed images.
```
## Running and checking your compression on Generated sub-frames
```
#Generate and copy the generated consecutive frames to the base and next frames.  

python3 $PULP_ENV/clip_py_ref/video_to_frames.py $PULP_ENV/clip_py_ref/tj_full.mp4 -sf 1990 -n 2 -xo 85 -yo 50 -xp 32 -yp 32 -dth 10
cp frames/frame1_hex.txt nf_sub_img.txt
cp frames/frame0_hex.txt bf_sub_img.txt

# Optional view hex files as image (alternative to the jpg display)

python3 $PULP_ENV/clip_py_ref/plot_img_hex_dump.py bf_sub_img.txt &
python3 $PULP_ENV/clip_py_ref/plot_img_hex_dump.py nf_sub_img.txt &

#from the simulation prompt run the application

ddp23_make APP=vid_cmprs

# As usual this will generate the compressed output diff_cmpr_out.txt

# To check from the sim terminal:

python3 $PULP_ENV/clip_py_ref/check_dco.py
# This will report correctness of your compression.
# It decompress the difference frame into: rcvrd_diff_frame_hex.txt   
# Then generates the recovered next frame: rcvrd_nf_frame_hex.txt
# Compares with the original next frame.
```
## Debugging reported compression error
```
diff  $PULP_ENV/../sim/rcvrd_nf_frame_hex.txt $MY_DDP23_APPS/vid_cmprs/nf_sub_img.txt
# instead of diff you can try more friendly meld GUI diff
meld $PULP_ENV/../sim/rcvrd_nf_frame_hex.txt $MY_DDP23_APPS/vid_cmprs/nf_sub_img.txt
```
The utility also generate the intermediate difference frame at the sim folder named rcvrd_diff_frame_hex.txt  
In case you generated the frames automatically by above flow you may as well diff with original difference as follow 
```
diff $PULP_ENV/../sim/rcvrd_diff_frame_hex.txt $MY_DDP23_APPS/vid_cmprs/frames/diff_frame1_hex.txt
# instead of diff you can try more friendly meld GUI
meld $PULP_ENV/../sim/rcvrd_diff_frame_hex.txt $MY_DDP23_APPS/vid_cmprs/frames/diff_frame1_hex.txt
```
