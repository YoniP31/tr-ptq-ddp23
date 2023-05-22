#include <ddp23_libs.h>

/****************************** MACROS ******************************/

// XBOX SW addressing defines
#define XBOX_APB_BASE_ADDR 0x1A400000   // APB MAPPED
#define XBOX_TCM_BASE_ADDR 0x00200000   // TCM MAPPED

#define XBOX_TCM_ADDR(mem_idx,line_idx,word_idx) (XBOX_TCM_BASE_ADDR+(mem_idx*1024*32)+(line_idx*32)+(word_idx*4))

 // Addresses of bade and Next char 2D array of multiple lines each of 32 bytes
#define BF_SUB_IMG_ADDR ((volatile unsigned int  *)  XBOX_TCM_ADDR(0,0,0))  // base frame sub image
#define NF_SUB_IMG_ADDR ((volatile unsigned int  *)  XBOX_TCM_ADDR(0,32,0)) // next frame sub image

# define SUB_IMG_NUM_BYTES (32*32) # Total number of bytes in the sub-image window.


// SW-HW TCM CMD/STATUS handshake TCM locations addressing 
#define XLRTR_TCM_CMD_ADDR    ((volatile unsigned int *)   XBOX_TCM_ADDR(0,0,64))
#define XLRTR_TCM_STATUS_ADDR ((volatile unsigned int *)   XBOX_TCM_ADDR(0,0,65))


/*********************************************************************************/

load_sub_img_file(char * dst_addr, char * file_name)  {
    
  /* Loading sub image from file */
    
  bm_printf("C MSG: Loading sub image from file %s to address 0x%08x\n",file_name,dst_addr) ; 
  unsigned int img_file  = bm_fopen_r("app_src_dir/bf_sub_img.txt") ; // Open the image input file
 
  // Starting a SOC level file to memory copy transfer
  bm_start_soc_load_hex_file (img_file, SUB_IMG_NUM_BYTES, (unsigned char *) dst_addr) ; 

  // Polling till transfer completed (SW may also do other stuff mean while)
  int num_loaded = 0 ;
  while (num_loaded==0) num_loaded = bm_check_soc_load_hex_file () ; // num_loaded!=0 indicates completion.
  
  bm_printf("C MSG: Loaded %d bytes\n",num_loaded) ;

  
  bm_fclose(img_file); // Close image input file.

}

//---------------------------------------------------------------------------------------------

 save_diff_cmpr_out(char * diff_cmpr_out, int num_bytes, char * out_file_name) {
 
 // Save the diff compressed output file

 unsigned int out_file  = bm_fopen_w(out_file_name) ; // Open the output file

 bm_dump_hex_file (out_file, diff_cmpr_out, num_bytes);

 bm_fclose(out_file); // Close the output file.

}

//---------------------------------------------------------------------------------------------


int diff_cmprs(char * bf_sub_img, char * nf_sub_img, char * diff_cmpr_out) {
    
    /* Check Difference between the two images, and write the compressed vector  */
    
    int dco_idx = 0 ; // diff_cmpr_out index
    int zero_diff_cnt = 0 ; // count current consecutive zeros
    
    for (int i=0; i<SUB_IMG_NUM_BYTES ; i++) {                  // Loop over all bytes
       unsigned char diff = nf_sub_img[i] - bf_sub_img[i] ;
       // bm_printf("i=%d :bf_sub_img[i]=%02x , bf_sub_img[i]=%02x\n", i, bf_sub_img[i] , nf_sub_img[i]); // DEBUG Print Example
       char diff_exist = (diff !=0) ;
       char is_last_idx = (i==(SUB_IMG_NUM_BYTES-1));
       if (diff_exist) {    // write number of zeros so far when a difference is detected.
           if (zero_diff_cnt!=0) {   
            diff_cmpr_out[dco_idx++] = 0 ;
            diff_cmpr_out[dco_idx++] = zero_diff_cnt ;
           }
           diff_cmpr_out[dco_idx++] = diff ; // write diffrence value if not zero.
           zero_diff_cnt = 0 ;
       } else {
          zero_diff_cnt++ ;
          if ((is_last_idx)||(zero_diff_cnt==255)) { // 255 (0xff) is the limit compressed zeros count.
            diff_cmpr_out[dco_idx++] = 0 ;
            diff_cmpr_out[dco_idx++] = zero_diff_cnt ;  
            zero_diff_cnt = 0 ;         
          }
       }
    }
    
 
    return dco_idx;
}

//----------------------------------------------------------------------------------------------

int main() {
    
 bm_printf("\nHELLO DDP23 VIDEO COMPRESSION\n"); 

 // Locate the Base and Next of multiple lines each of 32 bytes,  cast to 2D-array
  unsigned char (* bf_sub_img)[32] = (unsigned char **) BF_SUB_IMG_ADDR; // Base
  unsigned char (* nf_sub_img)[32] = (unsigned char **) NF_SUB_IMG_ADDR; // Next

  load_sub_img_file((char *)bf_sub_img,"bf_sub_img.txt"); // Load base frame sub image
  load_sub_img_file((char *)nf_sub_img,"nf_sub_img.txt"); // Load next frame sub image
  
  char diff_cmpr_out[SUB_IMG_NUM_BYTES*2] ; // size should be enough for worst-case output
  
  int cmpr_byte_length = diff_cmprs((char *)bf_sub_img,(char *)nf_sub_img,(char *)diff_cmpr_out) ;

  // Save the diff comprased output file at the sim folder
  save_diff_cmpr_out(diff_cmpr_out, cmpr_byte_length, "../diff_cmpr_out.txt"); 


  sim_finish();  // flag to trigger execution termination 
    
 return 0;
 
 
}
