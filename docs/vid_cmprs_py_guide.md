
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

python3 $PULP_ENV/clip_py_ref/plot_img_hex_dump.py bf_sub_img.txt
python3 $PULP_ENV/clip_py_ref/plot_img_hex_dump.py nf_sub_img.txt
```

** TMP Advanced**

```
python video_to_frames.py tj_full.mp4 -sf 2000 -n 2 -cw 0.76 -sc 0.527    

 => 256 X 190 (48,640 pixels)
 
python video_to_frames.py tj_full.mp4 -sf 2000 -n 2  -cw 0.76 -sc 0.263
 
 => w_s=128,h_s=95
 
 
# To view image by python
python plot_img_hex_dump.py  frames/frame1_hex.txt # Example


display -resize 200 200 frames/frame1.jpg

-------------------------------
~full frame
python $PULP_ENV/clip_py_ref/video_to_frames.py $PULP_ENV/clip_py_ref/tj_full.mp4 -sf 5000 -n 2 -sc 1 -xp 256 -yp 192 -dth 10
python3 $PULP_ENV/clip_py_ref/plot_img_hex_dump.py frames/frame0_hex.txt


32x32 candidate example:

python video_to_frames.py tj_full.mp4 -sf 5006 -n 2 -sc 0.5 -xp 64 -yp 64 -dth 10
```