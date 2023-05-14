#include <ddp23_libs.h>

/****************************** MACROS ******************************/

// XBOX SW addressing defines
#define XBOX_APB_BASE_ADDR 0x1A400000   // APB MAPPED
#define XBOX_TCM_BASE_ADDR 0x00200000   // TCM MAPPED

#define XBOX_TCM_ADDR(mem_idx,line_idx,word_idx) (XBOX_TCM_BASE_ADDR+(mem_idx*1024*32)+(line_idx*32)+(word_idx*4))

 // Addresses of bade and Next char 2D array of multiple lines each of 32 bytes
#define BF_SUB_IMG_ADDR ((volatile unsigned int  *)  XBOX_TCM_ADDR(0,0,0))  // base frame sub image
#define NF_SUB_IMG_ADDR ((volatile unsigned int  *)  XBOX_TCM_ADDR(0,32,0)) // next frame sub image

# define SUB_IMG_NUM_BYTES (32*32)


// SW-HW TCM CMD/STATUS handshake TCM locations addressing 
#define XLRTR_TCM_CMD_ADDR    ((volatile unsigned int *)   XBOX_TCM_ADDR(0,0,64))
#define XLRTR_TCM_STATUS_ADDR ((volatile unsigned int *)   XBOX_TCM_ADDR(0,0,65))


/*********************************************************************************/

load_sub_img_file(char * dst_addr, char * file_name)  {
    
  bm_printf("C MSG: Loading sub image from file %s to address 0x%08x\n",file_name,dst_addr) ; 
  unsigned int img_file  = bm_fopen_r("app_src_dir/bf_sub_img.txt") ; // Open the image input file
 
  // Starting a SOC level file to memory copy transfer
  bm_start_soc_load_hex_file (img_file, SUB_IMG_NUM_BYTES, (unsigned char *) dst_addr) ; 

  // Polling till transfer completed (SW may also do other stuff mean while)
  int num_loaded = 0 ;
  while (num_loaded==0) num_loaded = bm_check_soc_load_hex_file () ; // num_loaded!=0 indicates completion.
  
  bm_printf("C MSG: Loaded %d bytes\n",num_loaded) ;

  // Close image input files.
  bm_fclose(img_file); 

}

//---------------------------------------------------------------------------------------------


int main() {
    
 bm_printf("\nHELLO DDP23 VIDEO COMPRESSION\n"); 

 // Locate the Base and Next of multiple lines each of 32 bytes,  cast to 2D-array
  unsigned char (* bf_sub_img_addr)[32] = (unsigned char **) BF_SUB_IMG_ADDR; // Base
  unsigned char (* nf_sub_img_addr)[32] = (unsigned char **) NF_SUB_IMG_ADDR; // Next

  load_sub_img_file((char *)bf_sub_img_addr,"bf_sub_img.txt"); // Load base frame sub image
  load_sub_img_file((char *)bf_sub_img_addr,"nf_sub_img.txt"); // Load next frame sub image
  
  sim_finish();  // flag to trigger execution termination 
    
 return 0;
 
 
}
