
conda # perform on new terminal to activate anaconda for friendly python3 ; DO NOT ADD TO ~/.cshrc or ~/.bashrc 


cd $MY_DDP23_APPS/vid_cmprs
\rm ./*f_sub_img.txt 
\rm frames/*
python $PULP_ENV/clip_py_ref/video_to_frames.py $PULP_ENV/clip_py_ref/tj_full.mp4 -sf 1600  -n 2 -sc 1 -xp 32 -yp 32 -dth 10
cp frames/frame1_hex.txt nf_sub_img.txt
cp frames/frame0_hex.txt bf_sub_img.txt
python3 $PULP_ENV/clip_py_ref/plot_img_hex_dump.py bf_sub_img.txt

python3 $PULP_ENV/clip_py_ref/plot_img_hex_dump.py nf_sub_img.txt
