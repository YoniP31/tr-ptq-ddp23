#include <ddp23_libs.h> 

/****************************** MACROS ******************************/

// XBOX SW addressing defines
//#define XBOX_APB_BASE_ADDR 0x1A400000   // APB MAPPED accelerator address space ; Not in use for this app
#define XBOX_TCM_BASE_ADDR 0x00200000     // TCM MAPPED(Tightly Coupled Memory)  This is the base address of the accelerators memories from SW perspective.

//Following C macro can be used to easily address a location in the XBOX acceleration memory.
# define LOG2_LINES_PER_MEM 8
# define LINES_PER_MEM (2<<(LOG2_LINES_PER_MEM-1)) // Same as 2 to the power of LOG2_LINES_PER_MEM
# define XBOX_TCM_ADDR(mem_idx,line_idx,word_idx) (XBOX_TCM_BASE_ADDR+(mem_idx*1024*32)+(line_idx*32)+(word_idx*4))

 // Addresses of the base and Next char 2D array of multiple lines each of 32 bytes
#define FONTS_LIB_BASE_ADDR ((unsigned char *) XBOX_TCM_ADDR(0,0,0))  // Fonts library is loaded to xbox memory 0
#define AA_IMAGE_BASE_ADDR  ((unsigned char *) XBOX_TCM_ADDR(1,0,0))  // asci art image will br built into xbox memory 1


// SW-HW TCM CMD/STATUS handshake TCM locations addressing
// NOTICE following must be compliant with the relative used address in the accelerator code, this is NOT automated.
#define XLRTR_TCM_CMD_ADDR    ((volatile unsigned int *)   XBOX_TCM_ADDR(0,65,0))  // An agreed memory location to trigger commands to the accelerator. 
#define XLRTR_TCM_CMD_INFO    ((volatile unsigned int *)   XBOX_TCM_ADDR(0,65,1))  // An agreed memory location to transfer command related information between the software and the hardware.
#define XLRTR_TCM_STATUS_ADDR ((volatile unsigned int *)   XBOX_TCM_ADDR(0,65,2))  // An agreed memory location for the hardware to tell the SW status of execution such as 'done'.

// Few more application specific C macros


// Currently we support only upper case fonts 'A' to 'Z' (continues ASCII code)
#define FIRST_LIB_CHAR ('A')
#define LAST_LIB_CHAR  ('Z')
#define NUM_FONTS (LAST_LIB_CHAR-FIRST_LIB_CHAR+1)
#define SPACE (' ')

#define BYTES_PER_LINE 32         // Number of bytes per XBOX accelerator memory line 
#define AA_PIX_H        8         // Height of character font.
#define AA_PIX_W  BYTES_PER_LINE  // Width of charterer font 

#define BYTES_PER_FONT (AA_PIX_H*AA_PIX_W)             // Total number of bytes per font.  
#define FONTS_LIB_NUM_BYTES (NUM_FONTS*BYTES_PER_FONT) // Total number of bytes in fonts library.

#define STR_MAX_LEN 18 // Do not change !!! this is constrained by xbox hw.
#define AA_STRIDE   12
#define AA_OUT_ARR_MAX_W (((STR_MAX_LEN-1)*AA_STRIDE)+AA_PIX_W) 

//---------------------------------------------------------------------------------

// Enumerated type of different commands code
enum {CMD1_TBD=0,   // Place holder for accelertor command1
      CMD2_TBD=1    // Place holder for accelertor command2
     } xlrtr_cmd ;


/*********************************************************************************/

// This function is used to invoke the SOC level (System On Chip) to load the fonts library to xbox memory.

void load_fonts_lib_file(char * dst_addr, char * file_name)  {
    
  bm_printf("C MSG: Loading fonts library from file %s to address 0x%08x , size=%d bytes\n",file_name,dst_addr,FONTS_LIB_NUM_BYTES) ; 

  unsigned int fonts_lib_file  = bm_fopen_r(file_name) ; // Open the fonts lib input file  
 
  // Starting a SOC level file to memory copy transfer
  bm_start_soc_load_hex_file (fonts_lib_file, FONTS_LIB_NUM_BYTES, (unsigned char *) dst_addr) ; 

  // Polling till transfer completed (SW may also do other stuff mean while)
  int num_loaded = 0 ;
  while (num_loaded==0) num_loaded = bm_check_soc_load_hex_file () ; // num_loaded!=0 indicates completion.
  
  bm_printf("C MSG: Loaded %d bytes\n",num_loaded) ;

  bm_fclose(fonts_lib_file); // Close image input file.
}

//-------------------------------------------------------------------------------------------------------------------

// This function check the difference per byte between two lines and updates the compressed vector accordingly.

gen_aa_image (char * aa_str_in,                   // ascii-art input string
              char aa_image[][AA_OUT_ARR_MAX_W],  // buimage array to be built
              char fonts_lib_arr[][AA_PIX_W],     // fonts library array.
              char is_xltr_enabled )              // Indicates acceleor or non accelerator mode.
{    
    int aa_str_in_len = bm_strlen(aa_str_in) ; // Length of input string.
     
    for (int chr_idx=0; chr_idx<aa_str_in_len; chr_idx++) {  // // input char loop, parse charchter in string 
    
      char crnt_chr = aa_str_in[chr_idx] ;        // Current charchter in input string.      
      int  font_idx = crnt_chr - FIRST_LIB_CHAR ; // Relative font index in font memory  
      char mrg_pix_val ;                          // merged pixel incase of overlap
   
      // Copy the font to its place in the output image
      
      for (int font_row=0; font_row<AA_PIX_H; font_row++) {    // font row loop
        for (int font_col=0; font_col<AA_PIX_W; font_col++) {  // font column loop

           int font_mem_row = (font_idx*AA_PIX_H) + font_row ;     // font memory row for cirrent font row.
           char font_pix_val = fonts_lib_arr[font_mem_row][font_col] ;  // New font's pixle to write to the image.  

           int aa_image_col = (font_col*AA_STRIDE)+font_col ; // current column in generated image

           // transparency merging with previous pixel if needed
           if ((font_col<AA_STRIDE) && (font_pix_val==SPACE)) {
               char prev_pix_val = aa_image[font_row][aa_image_col] ; 
               mrg_pix_val = prev_pix_val ;
           }
           else mrg_pix_val = font_pix_val ; 
                   
           // Write the pixel to the image        
           int aa_img_col = (font_col*AA_STRIDE)+font_col ; // Desired column at the generated image.     
           aa_image[font_row][aa_img_col] = mrg_pix_val ;
           
        } // font row loop
      } // font column loop
    } // input char loop 
}

//---------------------------------------------------------------------------------------------

void dump_aa_image(char aa_image[][AA_OUT_ARR_MAX_W], char * aa_out_file_name) { // Dump generated ascii art to file.

  unsigned int aa_out_f  = bm_fopen_r(aa_out_file_name) ; // Open the fonts lib input file  
 

  bm_fclose(aa_out_f); // Close image input file.


}

//---------------------------------------------------------------------------------------------

int main() {
    
 bm_printf("\nHELLO DDP24 ASCII ART\n"); 

  int is_xltr_enabled = 0 ; // 1: enabled ; 0: disabled

 // Locate the fonts library of multiple lines each of 32 bytes,  cast to 2D-array
  char (* fonts_lib_arr)[BYTES_PER_LINE] = (char **) FONTS_LIB_BASE_ADDR; 

  load_fonts_lib_file((char *)fonts_lib_arr,"app_src_dir/fonts_lib.txt"); 
  
  //Locate the generate aa image, cast to 2D-array
  char (* aa_image)[AA_OUT_ARR_MAX_W] = (char **) AA_IMAGE_BASE_ADDR; 
   
  // Performance time stamping initilize 
  int start_cycle,end_cycle ;            // For performance checking.  
  ENABLE_CYCLE_COUNT ;                   // Enable the cycle counter
  RESET_CYCLE_COUNT  ;                   // Reset counter to ensure 32 bit counter does not wrap in-between start and end.   
  GET_CYCLE_COUNT_START(start_cycle) ;   // Capture the cycle count before the operation.

  char ascii_art_str[STR_MAX_LEN] = "ABCDEF" ; // TMP to be provided by some file/user interface
  
  gen_aa_image(ascii_art_str, aa_image, fonts_lib_arr, is_xltr_enabled) ;

  // Performance time stamping report
  GET_CYCLE_COUNT_END(end_cycle) ;  // Capture the cycle count after the operation.
  int cycle_cnt = end_cycle-start_cycle ; // Calculate consumed cycles.  
  bm_printf("Ascii-Art generation took %d cycles \n\n",cycle_cnt); // Report

  dump_aa_image(aa_image,"ascii_art_out.txt") ; // Dump generated ascii art to file.

  //Save the ascii_art output file at the sim folder
  //save_aa(aa_img, cmpr_byte_length, "../aa_img_out_out.txt"); 

  sim_finish();  // flag to trigger execution termination 
    
 return 0;
 
 
}

//====================================================================================

/*

#if 0  // TMP UNUSED REF
void save_diff_cmpr_out(char * diff_cmpr_out, int num_bytes, char * out_file_name) {
 // Save the diff compressed output file

 unsigned int out_file  = bm_fopen_w(out_file_name) ; // Open the output file

 // Dumps the 'num_bytes' bytes starting at address of 'diff_cmpr_out' to the file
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
           // Keep Polling til status returned from accelerator is not zero            
           while (!polling_done) polling_done = ((*XLRTR_TCM_STATUS_ADDR)!=0); 

       } else {  
           // Non Accelerated mode - Simple subtraction loop   
           for (int i=0; i<BYTES_PER_LINE ; i++)  diff_line[i] = nf_line[i] - bf_line[i] ;          
       }
}
#endif
*/

//---------------------------------------------------------------------------------------------
