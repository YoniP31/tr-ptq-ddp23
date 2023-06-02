
```
conda # perform on new terminal to activate anaconda for friendly python3 ; DO NOT ADD TO ~/.cshrc or ~/.bashrc 

cd $MY_DDP23_APPS/vid_cmprs

\rm frames/* # Remove previously generated frames

# Generate a sequence of sub frames out of the Tom & Jerry cartoon clip:

To See utility flags:
python $PULP_ENV/clip_py_ref/video_to_frames.py -h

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

# Full frame Image:
python $PULP_ENV/clip_py_ref/video_to_frames.py $PULP_ENV/clip_py_ref/tj_full.mp4 -sf 2000 -n 2 -xp 256 -yp 192 -dth 10

# to display:
display -resize 512x384 frames/frame0.jpg & 
display -resize 512x384 frames/frame1.jpg &
display -resize 512x384 frames/diff_frame1.jpg &

# Remember to kill displayed images.

# 32x32 image in the middle :
python $PULP_ENV/clip_py_ref/video_to_frames.py $PULP_ENV/clip_py_ref/tj_full.mp4 -sf 2000 -n 2 -xo 128 -yo 96 -xp 32 -yp 32 -dth 10

cp frames/frame1_hex.txt nf_sub_img.txt
cp frames/frame0_hex.txt bf_sub_img.txt

# Optional view hex files as image
python3 $PULP_ENV/clip_py_ref/plot_img_hex_dump.py bf_sub_img.txt
python3 $PULP_ENV/clip_py_ref/plot_img_hex_dump.py nf_sub_img.txt
```

**Checking your compressed output result**
```
# Right after running 
ddp23_make APP=vid_cmprs
# from the sim terminal run:
python $PULP_ENV/clip_py_ref/check_dco.py

o Verify, execute:
diff $PULP_ENV/../sim/rcvrd_nf_frame_hex.txt $MY_DDP23_APPS/vid_cmprs/nf_sub_img.txt
instead of diff you can try more friendly meld or tkdiff if available

The utility also generate the intermediate difference frame  
For debug, in case you generated the frames automatically by above flow you may as well diff with original difference as follow 
diff rcvrd_diff_frame_hex.txt $MY_DDP23_APPS/vid_cmprs/frames/diff_frame1_hex.txt
(instead of diff you can try more friendly meld or tkdiff if available)

````