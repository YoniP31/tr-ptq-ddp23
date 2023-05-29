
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
def v2f (src_file_name, start_frame_idx, num_frames, scale, crop_w, crop_h, xp,yp):

    vid = cv2.VideoCapture(src_file_name) # Read the video from specified path

    totalFrames = vid.get(cv2.CAP_PROP_FRAME_COUNT) # get total number of frames
    
    xyp_mode = (xp!=-1) or (yp!=-1)
    if xyp_mode :
       print('Explicit target mode detected')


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
            

            if xyp_mode:
            
                size_factor = (height*scale)/yp
               
                height_c = int(yp*size_factor)
                width_c  = int(xp*size_factor)

                y_bot = max((height-height_c)//2-1,0)  
                y_up  = min(y_bot + height_c,height-1)

                x_left  = max((width-width_c)//2-1,0)  
                x_right = min(x_left + width_c,width-1)
                                     
                frame_c = frame[y_bot:y_up, x_left:x_right]            
                                               
                w_s = xp 
                h_s = yp

                # print('height_c=%d,width_c=%d'%(height_c,width_c))
                # print('sf=%.2f,y_bot=%d,y_up=%d,x_left=%d,x_right=%d'%(size_factor,y_bot,y_up,x_left,x_right))
             
                            
            else:

                h_rmv = height - int(height*crop_h)
                y_bot = h_rmv//2 
                y_up  = height - (h_rmv//2) 
                
                w_rmv = width - int(width*crop_w)            
                x_left = w_rmv//2 
                x_right = width - (w_rmv//2) 
                                  
                frame_c = frame[y_bot:y_up, x_left:x_right]            
                
                height_c,width_c = frame_c.shape[:2]
                                
                w_s = int(round(width_c*scale,0))
                h_s = int(round(height_c*scale,0))  

                
                 
            frame_s = cv2.resize(frame_c, (w_s,h_s), interpolation=cv2.INTER_NEAREST)
            
            DO_MANIP = True
            if DO_MANIP :
                 frame_s = cv2.blur(frame_s,(2,2))
                 frame_s = cv2.cvtColor(frame_s, cv2.COLOR_BGR2GRAY)
                 #frame_s = (frame_s//4)*4
                 is_gray = True
            else:
                 is_gray = False
                 
            # TMP experiment reduce to 8bit color quality - poor color quality (need quantization)
            TEST_8bitColor = False
            if TEST_8bitColor :
              for r in range(h_s) :
               for c in range(w_s) :
                  frame_s[r,c] = ( (frame_s[r,c][0]>>6)<<6 , (frame_s[r,c][1]>>5)<<5 , (frame_s[r,c][1]>>5)<<5)         
                                   
            cv2.imwrite(name, frame_s)# writing the extracted images
            dump_hex(name_pref,frame_s)

            if (frame_idx>0) :
              (diff_frame_s,crctn_frame) = np.vectorize(get_diff)(frame_s,prev_frame_s)              
              cv2.imwrite(diff_name, diff_frame_s)
              dump_hex(diff_name_pref,diff_frame_s)

              # count how many pixels changed.              
              if not is_gray :
                diff_bool_arr_rgb = np.empty((h_s,w_s,3))
                diff_bool_arr = np.empty((h_s,w_s))              
                diff_bool_arr_rgb = (frame_s != prev_frame_s) 
                diff_bool_arr = np.any(diff_bool_arr_rgb,axis=2) # compare entire rgb , reduce dimnssion.
                num_changed = np.count_nonzero(diff_bool_arr)
              else:                         
                num_changed = np.count_nonzero(diff_frame_s)
              all_frames_num_changed += num_changed

              num_total = h_s*w_s
              all_frames_total += num_total
              print('number of changed pixels= %d/%d (%d%%)' % (num_changed,num_total,100*num_changed//num_total))
              prev_frame_s = (frame_s - crctn_frame)
            else :
              prev_frame_s = frame_s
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
ap.add_argument('-sc'  , metavar='<scale>'    , type=str,  default='1', help='image scaling factor')
ap.add_argument('-cw'  , metavar='<crop_w>'   , type=str, default='1' , help='crop_w factor')
ap.add_argument('-ch'  , metavar='<crop_h>'   , type=str, default='1' , help='crop_h factor')
ap.add_argument('-xp'  , metavar='<crop_h>'   , type=str, default='-1' , help='target x pixels around center')
ap.add_argument('-yp'  , metavar='<crop_h>'   , type=str, default='-1' , help='target y pixels around center')
ap.add_argument('-dth'  , metavar='<diff_th>' , type=str, default='0' , help='diff threshold')

args = ap.parse_args()

if int(args.nf) <= 1 :
  print('\nERROR: number of frames -nf should be at least 2\n')
  exit()

v2f (src_file_name=args.sfn,start_frame_idx=int(args.sfi),num_frames=int(args.nf),\
     scale=float(args.sc),crop_w=float(args.cw),crop_h=float(args.ch),xp=int(args.xp),yp=int(args.yp)) ; 
