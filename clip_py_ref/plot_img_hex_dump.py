import sys
import numpy as np
import matplotlib.pyplot as plt

#-------------------------------------------------------------------------------

def plot_img(img_array, pause_seconds) :
   size_factor = 0.05
   sy = img_array.shape[0]*size_factor
   sx = img_array.shape[1]*size_factor
   plt.figure(figsize=(sy,sx))
   plt.imshow(img_array,cmap='gray',vmin=0,vmax=255,interpolation='quadric')    
   plt.draw()
   plt.pause(pause_seconds)
   plt.clf()

#-------------------------------------------------------------------------------

# main

if __name__ == '__main__':

  if len(sys.argv)!=2:
     print("Missing Argument, Quitting")
     exit()

  img_hex_dump_file_name = sys.argv[1]
  imgF = open(img_hex_dump_file_name,'r')  

  (num_row_str,num_col_str) = imgF.readline().split()
  (num_row,num_col) = (int(num_row_str),int(num_col_str))
  
  
  imgArr = np.arange(num_row*num_col).reshape(num_row,num_col)
  
  valIdx = 0
  done = False
  for line in imgF :  
    for hexValStr in line.split() :
      rowIdx = valIdx // num_col
      colIdx = valIdx - (rowIdx*num_col)
      imgArr[rowIdx,colIdx] = int(hexValStr,16)
      valIdx = valIdx+1
      done = (valIdx==(rowIdx*num_col))
      if done :
        break
    if done :
     break    
    
  plot_img(imgArr,5)  
  imgF.close() 
   