#include <ddp23_libs.h>

/****************************** MACROS ******************************/

// XBOX SW addressing defines
//#define XBOX_APB_BASE_ADDR 0x1A400000   // APB MAPPED // Not in use for this app
#define XBOX_TCM_BASE_ADDR 0x00200000   // TCM MAPPED

#define XBOX_TCM_ADDR(mem_idx,line_idx,word_idx) (XBOX_TCM_BASE_ADDR+(mem_idx*1024*32)+(line_idx*32)+(word_idx*4))

 // Addresses of bade and Next char 2D array of multiple lines each of 32 bytes
#define BF_SUB_IMG_ADDR ((volatile unsigned int  *)  XBOX_TCM_ADDR(0,0,0))  // base frame sub image
#define NF_SUB_IMG_ADDR ((volatile unsigned int  *)  XBOX_TCM_ADDR(0,32,0)) // next frame sub image

#define DIFF_LINE ((volatile unsigned int  *)  XBOX_TCM_ADDR(0,64,0)) // Intermediate next-base line difference

// SW-HW TCM CMD/STATUS handshake TCM locations addressing 
#define XLRTR_TCM_CMD_ADDR    ((volatile unsigned int *)   XBOX_TCM_ADDR(0,65,0))
#define XLRTR_TCM_CMD_INFO    ((volatile unsigned int *)   XBOX_TCM_ADDR(0,65,1))
#define XLRTR_TCM_STATUS_ADDR ((volatile unsigned int *)   XBOX_TCM_ADDR(0,65,2))


# define BYTES_PER_LINE 32
# define NUM_LINES 32
# define SUB_IMG_NUM_BYTES (NUM_LINES*BYTES_PER_LINE)

//---------------------------------------------------------------------------------

enum {XLRTR_SUB_CMD=0,   // Subtract lines command
      XLRTR_CNZ_CMD=1    // Count Zeros Command
     } xlrtr_cmd ;


/*********************************************************************************/

void load_sub_img_file(char * dst_addr, char * file_name)  {
    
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

void save_diff_cmpr_out(char * diff_cmpr_out, int num_bytes, char * out_file_name) {
 // Save the diff compressed output file

 unsigned int out_file  = bm_fopen_w(out_file_name) ; // Open the output file

 bm_dump_hex_file (out_file, diff_cmpr_out, num_bytes);

 bm_fclose(out_file); // Close the output file.

}

//---------------------------------------------------------------------------------------------

void subtract_line (unsigned char * bf_line, unsigned char * nf_line, 
                    unsigned char * diff_line, int line_idx,
                    int is_xltr_enabled) {
         
       if(is_xltr_enabled) {

           // Accelerated calculation of diff
           
           *XLRTR_TCM_STATUS_ADDR = 0 ; // initialize done polling indication // TODO use a real done
           *XLRTR_TCM_CMD_INFO = line_idx ; //  provide line index
           *XLRTR_TCM_CMD_ADDR = XLRTR_SUB_CMD ; // Trigger accelerator , after providing info            
           char polling_done=0 ;  // Polling to check if accelerator is done         
           while (!polling_done) polling_done = ((*XLRTR_TCM_STATUS_ADDR)!=0); 


       } else {  
           // Non Accelerated mode   
           for (int i=0; i<BYTES_PER_LINE ; i++)  diff_line[i] = nf_line[i] - bf_line[i] ;          
       }
}

//---------------------------------------------------------------------------------------------

int num_cz_from_idx(unsigned char *  diff_line, int start_idx, char is_xltr_enabled) {
    
   // Number of consecutive zeros in line starting from given index within line
    


   int num_cz = 0 ;

   is_xltr_enabled = 0 ; // TEMP!!!! OVERWRITE PARAM, TO BE REMOVED ONCE XLRTR IS SUPPORTED !!!   
   if  (is_xltr_enabled) {
       
       //  XLRTR INTERFACE 
       // Make sure it is well supported by xbox_xlrtr_vid_cmprs.sv

       *XLRTR_TCM_STATUS_ADDR = 0 ; // initialize done polling indication // TODO use a real done
       *XLRTR_TCM_CMD_INFO = start_idx ;       
       *XLRTR_TCM_CMD_ADDR = XLRTR_CNZ_CMD ; // Trigger accelerator , after providing info
       char polling_done=0 ;  // Polling to check if accelerator is done         
       while (!polling_done) polling_done = ((*XLRTR_TCM_STATUS_ADDR)!=0); 
       num_cz = *XLRTR_TCM_CMD_INFO  ;                    
   } 
   
   else {  // Non Accelerated   

      for (int i=start_idx; i<BYTES_PER_LINE ; i++) {
         if (diff_line[i]==0) num_cz+=1 ; 
         else break ;
      }      
   }
   
   return num_cz ;   
}

//----------------------------------------------------------------------------------------------

int diff_cmprs_line (unsigned char * bf_line, unsigned char * nf_line,  // Base and next frames lines
                     char * diff_cmpr_out,              // difference vector (passed by reference)
                     int dco_idx,
                     unsigned char *zero_diff_cnt_ptr,  // zero counter argument (passed by reference)
                     int line_idx,
                     char is_xltr_enabled
                    ) {

    unsigned char * diff_line = (unsigned char *) DIFF_LINE; // Intermediate next-base line difference

    subtract_line (bf_line, nf_line, diff_line, line_idx, is_xltr_enabled) ;

    unsigned char zero_diff_cnt =  *zero_diff_cnt_ptr ; // count current consecutive zeros

    int i ;
    while (i < BYTES_PER_LINE) {
            
       int num_cz = num_cz_from_idx(diff_line, i, is_xltr_enabled) ; // Number of consecutive zeros in line starting from given index within line
       i += num_cz ;
       if (num_cz>0) { // one or more consecutive zeros detected in line

           int zero_diff_cnt_sum = zero_diff_cnt + num_cz ;
           
           int over_ff_limit = zero_diff_cnt_sum - 255 ;
           if (over_ff_limit >= 0) {
             zero_diff_cnt = (unsigned char) over_ff_limit ;
             diff_cmpr_out[dco_idx++] = 0 ;
             diff_cmpr_out[dco_idx++] = 255 ;             
           }             
           else {
             zero_diff_cnt = (unsigned char) zero_diff_cnt_sum  ;
             if (i<BYTES_PER_LINE) {
               diff_cmpr_out[dco_idx++] = 0 ;
               diff_cmpr_out[dco_idx++] = zero_diff_cnt ;             
             } 
           }      
       } else  { // non zero difference
         diff_cmpr_out[dco_idx++] = diff_line[i];
         zero_diff_cnt = 0 ;
       }       
       i++ ;
    }  // while 
    
    //bm_printf("DBG: zero_diff_cnt = %d ; dco_idx = %d\n",zero_diff_cnt,dco_idx); // Example of debug print
    *zero_diff_cnt_ptr = zero_diff_cnt ;
    return dco_idx;
}

//---------------------------------------------------------------------------------------------

int diff_cmprs(char * bf_sub_img, char * nf_sub_img, char * diff_cmpr_out, char is_xltr_enabled) {
    
    int dco_idx = 0; // diff_cmpr_out index
    int zero_diff_cnt = 0 ; // count current consecutive zeros
    
    for (int ri=0; ri<NUM_LINES ; ri++) {
 
      dco_idx = diff_cmprs_line ((unsigned char *)(&(bf_sub_img[ri*BYTES_PER_LINE])), (unsigned char *)(&(nf_sub_img[ri*BYTES_PER_LINE])), 
                     diff_cmpr_out, dco_idx, &zero_diff_cnt, ri,
                     is_xltr_enabled);
    }

    if (zero_diff_cnt!=0) {
      diff_cmpr_out[dco_idx++] = 0 ;
      diff_cmpr_out[dco_idx++] = zero_diff_cnt ;        
    } 
    return dco_idx;
}

//----------------------------------------------------------------------------------------------

int main() {
    
 bm_printf("\nHELLO DDP23 VIDEO COMPRESSION\n"); 

  int is_xltr_enabled = 1 ; // 1: enabled ; 0: disabled

 // Locate the Base and Next of multiple lines each of 32 bytes,  cast to 2D-array
  unsigned char (* bf_sub_img)[BYTES_PER_LINE] = (unsigned char **) BF_SUB_IMG_ADDR; // Base
  unsigned char (* nf_sub_img)[BYTES_PER_LINE] = (unsigned char **) NF_SUB_IMG_ADDR; // Next

  load_sub_img_file((char *)bf_sub_img,"bf_sub_img.txt"); // Load base frame sub image
  load_sub_img_file((char *)nf_sub_img,"nf_sub_img.txt"); // Load next frame sub image
  
  char diff_cmpr_out[SUB_IMG_NUM_BYTES*2] ; // size should be enough for worst-case output
  
  int start_cycle,end_cycle ; // For performance checking.
  
  ENABLE_CYCLE_COUNT ; // Enable the cycle counter
  RESET_CYCLE_COUNT  ; // Reset counter to ensure 32 bit counter does not wrap in-between start and end.   
  GET_CYCLE_COUNT_START(start_cycle) ;   

  int cmpr_byte_length = diff_cmprs((char *)bf_sub_img,(char *)nf_sub_img,(char *)diff_cmpr_out,is_xltr_enabled) ;

  GET_CYCLE_COUNT_END(end_cycle) ;
  int cycle_cnt = end_cycle-start_cycle ;
  
  bm_printf("Compression took %d cycles \n\n",cycle_cnt);

  // Save the diff compressed output file at the sim folder
  save_diff_cmpr_out(diff_cmpr_out, cmpr_byte_length, "../diff_cmpr_out.txt"); 

  sim_finish();  // flag to trigger execution termination 
    
 return 0;
 
 
}
