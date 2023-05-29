
# Invoke by : python $PULP_ENV/clip_py_ref/check_dco.py

import os
import numpy as np

#----------------------------------------------------------------------------------

def dump_hex(name_pref,img_array) :
  name = name_pref + '_hex.txt'
  f = open(name,'w')
  print('Generating ' + name)
  nr,nc =  img_array.shape
  for r in range(nr) :
    for c in range(nc) :    
      f.write(' %02x' % img_array[r,c])
    f.write('\n')
  f.close()
  
#-----------------------------------------------------------------------------------

def read_frame(frame_file_path) :

  print('Reading base frame %s' % frame_file_path)

  imgF = open(frame_file_path,'r')  

  (num_row,num_col) = (32,32) 
  img_arr = np.zeros(num_row*num_col,dtype=int).reshape(num_row,num_col)
  
  val_idx = 0
  done = False
  for line in imgF : 
    for hex_val_str in line.split() :  
      rowIdx = val_idx // num_col
      colIdx = val_idx - (rowIdx*num_col)
      img_arr[rowIdx,colIdx] = int(hex_val_str,16)
      val_idx = val_idx+1
      done = (val_idx==(rowIdx*num_col))
      if done :
        break
    if done :
     break    
 
  return img_arr 

#------------------------------------------------------------------------------------------------

def read_dco(dco_file_path) :

  print('Reading diff compressed output file (dco) %s' % dco_file_path)

  dcoF = open(dco_file_path,'r')  

  (num_row,num_col) = (32,32)
 
  dco_vec = np.zeros(2*num_row*num_col,dtype=int) # enough for worst case
  
  val_idx = 0
  for line in dcoF : 
    for hex_val_str in line.split() :  
       dco_vec[val_idx] = int(hex_val_str,16)
       val_idx = val_idx+1
     
  dco_vec_len = val_idx
  dco_vec = dco_vec[:dco_vec_len]
  # print('DBG: dco_vec_len=%d, dco_vec = %s' % (dco_vec_len,str(dco_vec)))  
  return (dco_vec,dco_vec_len)

#------------------------------------------------------------------------------------------------

# decompress he diff array.

def recover_df (dco_vec,dco_vec_len) :

  (num_row,num_col) = (32,32) 
  rdf_arr = np.zeros(num_row*num_col,dtype=int).reshape(num_row,num_col)

  dco_idx = 0
  rdf_idx = 0
  while (dco_idx < dco_vec_len) :
    dco_val = dco_vec[dco_idx]  
    if dco_val!=0 :
      row_idx = rdf_idx // num_row
      col_idx = rdf_idx %  num_row 
      rdf_arr[row_idx][col_idx] = dco_val
      rdf_idx+=1
    else :  # sco_val is zero 
      dco_idx+=1
      num_zeros = dco_vec[dco_idx]
      for i in range(num_zeros) :
        row_idx = rdf_idx // num_row
        col_idx = rdf_idx %  num_row 
        rdf_arr[row_idx][col_idx] = dco_val
        rdf_idx+=1
    dco_idx+=1      
  
  return rdf_arr


#-------------------------------------------------------------------------------------------------

def recover_nf(bf_img_arr, rdf_arr) :
  num_row,num_col = (32,32) 
  rnf_arr = np.zeros(num_row*num_col,dtype=int).reshape(num_row,num_col)
  rnf_arr = (bf_img_arr + rdf_arr)%256
  print('bf_img_arr[2,2]  + rnf_arr[2,2]) mod 256 = %x' % ((bf_img_arr[2,2] + rnf_arr[2,2])%256))
  return rnf_arr 
 
#------------------------------------------------------------------------------------------------

def check_rcvr(rnf_array, nf_img_arr) :
  if rnf_array.all() == nf_img_arr.all() :
    print('WELL DONE! Recovered and original frames are equal')
  else :
    print('SORRY, original next frame (nf) not recovered correctly!')
    print('To Verify, execute:')
    print('diff $PULP_ENV../sim/rcvrd_nf_frame_hex.txt $MY_DDP23_APPS/vid_cmprs/nf_sub_img.txt')
    
 
 
#------------------------------------------------------------------------------------------------

# MAIN

app_src_path  = os.getenv('MY_DDP23_APPS') + '/vid_cmprs/'
bf_file_path  = app_src_path + 'bf_sub_img.txt'
nf_file_path  = app_src_path + 'nf_sub_img.txt'
dco_file_path = os.getenv('PULP_ENV') + '/../sim/diff_cmpr_out.txt'  # diff compressed output file

bf_img_arr = read_frame(bf_file_path)
dco_vec,dco_vec_len = read_dco(dco_file_path)
rdf_array = recover_df (dco_vec,dco_vec_len)
dump_hex('rcvrd_diff_frame',rdf_array)
rnf_array = recover_nf(bf_img_arr, rdf_array) 
dump_hex('rcvrd_nf_frame',rnf_array)
nf_img_arr = read_frame(nf_file_path)
check_rcvr(rnf_array, nf_img_arr)