
import cv2  # IF NEEDED: pip install opencv-python
import os
import glob
import argparse
import numpy as np

#----------------------------------------------------------------------------------

def dump_hex(name_pref,img_array) :
  name = name_pref + '_hex.txt'
  f = open(name,'w')
  print('Creating ' + name)
  nr,nc =  img_array.shape
  # f.write('%d %d\n' % (nr,nc))  
  for r in range(nr) :
    for c in range(nc) :    
      f.write('%02x ' % img_array[r,c])
    f.write('\n')
  f.close()
  
#-----------------------------------------------------------------------------------

def get_diff(crnt_p,prev_p) :
    DIFF_TH = int(args.dth)
    
    abs_diff = abs(int(crnt_p)-int(prev_p))
    # print('DBG abs %d ; crnt %d ; prv %d' % (abs_diff,crnt_p,prev_p))     
    
    if abs_diff < DIFF_TH : # Under difference threshold
        diff_p = 0 
        crnt_p = prev_p # We adjust the current frame as if difference was 0          
    
    else : # Difference too high for 0
    
        if (crnt_p>=prev_p) :     
            diff_p = int(crnt_p) - int(prev_p)         
        else :  # crnt_p < prev_p     
            diff_p = 256 + int(crnt_p) - int(prev_p) # Cyclic 8bit difference, guaranteed to be positive

    # print('DBG diff %d ; crnt %d ; prv %d\n' % (diff_p,crnt_p,prev_p))     
    return (diff_p,crnt_p)
    
#----------------------------------------------------------------------------------
def v2f (vid, src_file_name, start_frame_idx, num_frames, xorig, yorig, xp,yp, mff_mode):
          
    frame_idx = 0 # frame idx
    all_frames_num_changed = 0 
    all_frames_total = 0
  
    while (frame_idx < num_frames) :
    
        success, frame = vid.read() # reading from frame
               
        if success:
           
            if mff_mode :            
              name_pref = './frames/frame_%d_%d_%d' % (frame_idx,xorig//32,yorig//32) 
              diff_name_pref = './frames/diff_frame_%d_%d_%d' % (frame_idx,xorig//32,yorig//32)     
            else :
              name_pref = './frames/frame' + str(frame_idx)
              diff_name_pref = './frames/diff_frame' + str(frame_idx)              

            name = name_pref + '.jpg'            
            diff_name = diff_name_pref + '.jpg'

            print('Creating ' + name)

            height,width = frame.shape[:2]  
            # print('Source frame size  height=%d,width=%d ' % (height,width))           
                
            # Resize frame from w=640,h=360 to w=256,h=192 pixels
            frame = frame[0:360,80:80+480]   # cropped orig frame to be in ratio of w=256,h=192 
            frame = cv2.resize(frame, (256,192), interpolation=cv2.INTER_NEAREST) # reshape to w=256,h=192
            frame = frame[yorig:yorig+yp,xorig:xorig+xp] # crop to desired window
                       
            # frame = cv2.blur(frame,(2,2)) # Blur frame 
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) # gray frame
                                                   
            if (frame_idx>0) :
              (diff_frame,crnt_frame) = np.vectorize(get_diff)(frame,prev_frame)              
              cv2.imwrite(diff_name, diff_frame)            
              dump_hex(diff_name_pref,diff_frame)

              # count how many pixels changed.              
              num_changed = np.count_nonzero(diff_frame)
              all_frames_num_changed += num_changed

              num_total = xp*yp
              all_frames_total += num_total
              print('number of changed pixels= %d/%d (%d%%)' % (num_changed,num_total,100*num_changed//num_total))
              prev_frame = crnt_frame
              cv2.imwrite(name, crnt_frame)# writing the extracted images
              dump_hex(name_pref,crnt_frame)
            else :
              prev_frame = frame
              cv2.imwrite(name, frame)# writing the extracted images      
              dump_hex(name_pref,frame)              
              
            frame_idx += 1 # count frames
       
        else:
            print ('ERROR: FAIL Reading frame index %d' % frame_idx)
            exit()
            
    print('\n all %d frames total number of changed pixels for this 32x32 sub-frame box = %d/%d (%d%%)\n' % (frame_idx-1,all_frames_num_changed,all_frames_total,100*all_frames_num_changed//all_frames_total))
    
#------------------------------------------------------------------------------------------------

def v2f_mff (vid,src_file_name, start_frame_idx, num_frames) :

  xp,yp = 32,32
  mff_mode=True
  for sf_xi in range(8):
     xorig = sf_xi*32 
     for sf_yi in range(6):
        yorig = sf_yi*32
        print('Calling v2f start_frame_idx=%d,xorig=%d,yorig=%d' %(start_frame_idx,xorig,yorig))
        v2f (vid,src_file_name, start_frame_idx, num_frames, xorig, yorig, xp,yp, mff_mode)
       
#------------------------------------------------------------------------------------------------
   
# MAIN

ap = argparse.ArgumentParser(description='Extract Frames out of mp4 clip',formatter_class=argparse.RawTextHelpFormatter)

ap.add_argument('sfn' , metavar='<clip_name>' , type=str, help='mp4 clip source file name')

ap.add_argument('-sfi' , type=str, default='0'  , help='Start Frame Index')
ap.add_argument('-nf'  , type=str, default='10' , help='Number of frames')
ap.add_argument('-xo'  , type=str, default='0'  , help='x origin (bottom index')
ap.add_argument('-yo'  , type=str, default='0'  , help='x origin (left index')
ap.add_argument('-xp'  , type=str, default='32' , help='target x pixels around center')
ap.add_argument('-yp'  , type=str, default='32' , help='target y pixels around center')
ap.add_argument('-dth' , type=str, default='10' , help='diff threshold')
ap.add_argument('-mff' , action='store_true'    , help='Multi-Frame Mode')

args = ap.parse_args()

if int(args.nf) <= 1 :
  print('\nERROR: number of frames -nf should be at least 2\n')
  exit()

src_file_name=args.sfn
vid = cv2.VideoCapture(src_file_name) # Read the video from specified path
totalFrames = vid.get(cv2.CAP_PROP_FRAME_COUNT) # get total number of frames
print('\n%s Clip frames captured' % src_file_name)
print('There are a total of %d frames adjusted to 192 lines by 256 columns each' % totalFrames)

totalFrames = vid.get(cv2.CAP_PROP_FRAME_COUNT) # get total number of frames

start_frame_idx=int(args.sfi)
num_frames=int(args.nf)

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


if (args.mff) :
    print('\nMulti-Frame mode enabled\n')
    v2f_mff (vid,src_file_name,start_frame_idx,num_frames)
    vif = open('./frames/vid_info.txt','w')
    vif.write('num_frames %d\n' % num_frames)
    vif.close()
else:
    v2f (vid,src_file_name,start_frame_idx,num_frames,
         xorig=int(args.xo),yorig=int(args.yo),xp=int(args.xp),yp=int(args.yp),mff_mode=False) ; 

# Release all space and windows once done
vid.release()
cv2.destroyAllWindows()
