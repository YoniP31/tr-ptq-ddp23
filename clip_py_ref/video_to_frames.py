
# IF NEEDED: pip install opencv-python

import cv2
import os
import glob
import argparse
import numpy as np

#----------------------------------------------------------------------------------

def dump_hex(name_pref,img_array) :
  name = name_pref + '_hex.txt'
  f = open(name,'w')
  print('Creating...' + name)
  nr,nc =  img_array.shape
  # f.write('%d %d\n' % (nr,nc))  
  for r in range(nr) :
    for c in range(nc) :    
      f.write('%02x ' % img_array[r,c])
    f.write('\n')
  f.close()
  
#-----------------------------------------------------------------------------------

def get_diff(p1,p2) :
    DIFF_TH = int(args.dth)
    abs_diff = (abs(int(p1)-int(p2)))
    if abs_diff > DIFF_TH :
      return (abs_diff,0)
    else :
      return (0,int(p1)-int(p2))   

#----------------------------------------------------------------------------------
def v2f (src_file_name, start_frame_idx, num_frames, xorig, yorig, xp,yp):

    vid = cv2.VideoCapture(src_file_name) # Read the video from specified path

    totalFrames = vid.get(cv2.CAP_PROP_FRAME_COUNT) # get total number of frames
    
    # Check Range Validity
    if (start_frame_idx >= 0) & (start_frame_idx <= totalFrames) : # check for valid start frame number    
      vid.set(cv2.CAP_PROP_POS_FRAMES,start_frame_idx) # set frame position
    else :
      print('ERROR: Start frame index is out of range')
      exit()
    if (start_frame_idx+num_frames) > totalFrames : # check for valid last frame requested    
      print('ERROR: start frame index + num_frames is out of range')
      exit()
          
    
    try:  # creating a folder named frames    
        if not os.path.exists('frames'):
            os.makedirs('frames')
        else : # if exist remove all previous files
            files = glob.glob('./frames/*')
            for f in files:
                 os.remove(f)        
    except OSError: # if not created then raise error
        print('Error: Creating directory of frames')
          
    frame_idx = 0 # frame idx
    all_frames_num_changed = 0 
    all_frames_total = 0
  
    while (frame_idx < num_frames) :
    
        success, frame = vid.read() # reading from frame
               
        if success:
                       
            name_pref = './frames/frame' + str(frame_idx) 
            name = name_pref + '.jpg'

            diff_name_pref = './frames/diff_frame' + str(frame_idx)
            diff_name = diff_name_pref + '.jpg'

            print('Creating...' + name)

            height,width = frame.shape[:2]  
            # print('Source frame size  height=%d,width=%d ' % (height,width))           
                
            # Resize frame from w=640,h=360 to w=256,h=192 pixels
            frame = frame[0:360,80:80+480]   # cropped orig frame to be in ratio of w=256,h=192 
            frame = cv2.resize(frame, (256,192), interpolation=cv2.INTER_NEAREST) # reshape to w=256,h=192
            frame = frame[yorig:yorig+yp,xorig:xorig+xp] # crop to desired window
                       
            # frame = cv2.blur(frame,(2,2)) # Blur frame 
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) # gray frame
                                                   
            cv2.imwrite(name, frame)# writing the extracted images
            dump_hex(name_pref,frame)

            if (frame_idx>0) :
              (diff_frame,crctn_frame) = np.vectorize(get_diff)(frame,prev_frame)              
              cv2.imwrite(diff_name, diff_frame)
              dump_hex(diff_name_pref,diff_frame)

              # count how many pixels changed.              
              num_changed = np.count_nonzero(diff_frame)
              all_frames_num_changed += num_changed

              num_total = xp*yp
              all_frames_total += num_total
              print('number of changed pixels= %d/%d (%d%%)' % (num_changed,num_total,100*num_changed//num_total))
              prev_frame = (frame - crctn_frame)
            else :
              prev_frame = frame
            frame_idx += 1 # count frames
            
        else:
            break
            
    print('\n all %d frames total number of changed pixels= %d/%d (%d%%)\n' % (frame_idx-1,all_frames_num_changed,all_frames_total,100*all_frames_num_changed//all_frames_total))
    
    # Release all space and windows once done
    vid.release()
    cv2.destroyAllWindows()

#------------------------------------------------------------------------------------------------
   
# MAIN

ap = argparse.ArgumentParser(description='Extract Frames out of mp4 clip',formatter_class=argparse.RawTextHelpFormatter)

ap.add_argument('sfn' , metavar='<app_name>' , type=str, help='mp4 clip source file name')

ap.add_argument('-sfi' , metavar='<frequency>', type=str, default='0' , help='Start Frame Index')
ap.add_argument('-nf'  , metavar='<frequency>', type=str, default='10', help='Number of frames')
# ap.add_argument('-sc'  , metavar='<scale>'    , type=str,  default='1', help='image scaling factor')
ap.add_argument('-xo'  , metavar='<x_orig>'   , type=str, default='80' , help='x origin (bottom index')
ap.add_argument('-yo'  , metavar='<y_orig>'   , type=str, default='112' , help='x origin (left index')
ap.add_argument('-xp'  , metavar='<x_pix>'   , type=str, default='32' , help='target x pixels around center')
ap.add_argument('-yp'  , metavar='<y_pix>'   , type=str, default='32' , help='target y pixels around center')
ap.add_argument('-dth' , metavar='<diff_th>' , type=str, default='10' , help='diff threshold')

args = ap.parse_args()

if int(args.nf) <= 1 :
  print('\nERROR: number of frames -nf should be at least 2\n')
  exit()

v2f (src_file_name=args.sfn,start_frame_idx=int(args.sfi),num_frames=int(args.nf),\
     xorig=int(args.xo),yorig=int(args.yo),xp=int(args.xp),yp=int(args.yp)) ; 
