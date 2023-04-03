#include <ddp23_libs.h>

//  Local definitions

#define GPP_FPGNIX_START_ADDR 0x1A300000
 
#define GPP_DDR_CMD_REG_ADDR    (volatile unsigned int *)(GPP_FPGNIX_START_ADDR + 4)    
#define GPP_DDR_STATUS_REG_ADDR (volatile unsigned int *)(GPP_FPGNIX_START_ADDR + 8)      
#define GPP_DDR_BUF_START_ADDR  (volatile unsigned int *)(GPP_FPGNIX_START_ADDR + 0x1000)


// Interface to FPFNIX DDR interface hardware
// Should correspond to .../ips/ddr/ddr2_read_write.v 

enum {SOC_CMD_STORE, SOC_CMD_LOAD} soc_cmd_t ;   
enum {DDR_INIT,DDR_IDLE, DDR_WRITE, DDR_READ} state_t ;
 
typedef union { 
  struct soc_ddr_cmd_fields {
    unsigned int ddr_addr : 26 ;
    unsigned int unused   :  2 ;
    unsigned int opc      :  4 ;     
  } cmd_field ;
  unsigned int cmd_word ;
} soc_ddr_cmd_t ;


//----------------------------------------------------------------------------------------

char init_ddr() {
    
  // Polling till DDR is ready
 int pol_max_itr = 100 ; // Timeout num iterations
 int itr_cnt = 0 ;
 unsigned int ddr_status = DDR_INIT ;
 bm_printf("Polling DDR status reg for checking calibration status\n") ;
 while ((itr_cnt++<pol_max_itr) && (ddr_status==DDR_INIT)) {
     ddr_status = *GPP_DDR_STATUS_REG_ADDR ;
     bm_printf("DDR Calibration status Polling itr#%d : GPP_DDR_STATUS_REG = %08x\n", itr_cnt, ddr_status) ;     
 }
 if (itr_cnt==pol_max_itr) {
     bm_printf("DDR Calibration FAIL, exceeded max poling iterations\n") ;
     return 0 ;
 } 
 else {
     bm_printf("\nCALIBRATION STATUS : DONE , DDR READY\n\n") ; 
     return 1 ;
 }  
 
} 

 
//----------------------------------------------------------------------------------------

    

void store_to_ddr(volatile unsigned int * soc_start_addr,   // Recommended for performance but not required to be word address aligned
                  volatile unsigned int   ddr_start_addr,   // TODO! Need to Check: Recommended/Must be be 4 words (128b) address aligned
                  int                     num_bytes,        // Must be multiplication of 16, other wise down-rounded with no warning !
                  char                    do_print)         // do print (for debug)                 
{
   unsigned int * gpp_ddr_buf = (unsigned int *)GPP_DDR_BUF_START_ADDR ;
   soc_ddr_cmd_t soc_ddr_cmd ;       
   
   unsigned int ddr_addr = ddr_start_addr ;
   
   for  (int i=0;i<(int)(num_bytes/16);i++) { 
   
      if (do_print) bm_printf("DDR_LIB Message: Storing ");
      
      // Copy 4 words (128b) from desired soc address to intermediate buffer 
      for (int j=3;j>=0;j--) {
          
            unsigned int val = soc_start_addr[(i*4)+j] ;
            gpp_ddr_buf[(i*4)+j] = val ;             
            if (do_print) bm_printf("%08X ",val) ;
      }
      
      // Issue Store Command per 4 words (128b)         
      soc_ddr_cmd.cmd_field.ddr_addr = ddr_addr+=16 ;
      soc_ddr_cmd.cmd_field.opc  = SOC_CMD_STORE ;  
      *GPP_DDR_CMD_REG_ADDR = soc_ddr_cmd.cmd_word ; 
      
      unsigned int ddr_status = *GPP_DDR_STATUS_REG_ADDR ;  // TODO: Real Polling on operation done (need to add op_done status bit in hardware)
                                                            // However it seems like few cycles are needed , thats why this volatile access is at least needed.            
      
      if (do_print) bm_printf("from SOC address %08X to DDR address %08X\n",&(soc_start_addr[i*4]),ddr_start_addr+(i*16)) ;
   }
       
} 

//----------------------------------------------------------------------------------------


void load_from_ddr(volatile unsigned int * soc_start_addr,   // Recommended for performance but not required to be word address aligned
                   volatile unsigned int   ddr_start_addr,   // TODO! Need to Check: Recommended/Must be be 4 words (128b) address aligned
                   int                     num_bytes,        // Must be multiplication of 16, other wise down-rounded with no warning !
                   char                    do_print)         // do print (for debug)                 
{        
   soc_ddr_cmd_t soc_ddr_cmd ;  

   unsigned int * gpp_ddr_buf = (unsigned int *)GPP_DDR_BUF_START_ADDR ;

   unsigned int ddr_addr = ddr_start_addr ;
    
   for  (int i=0;i<(int)(num_bytes/16);i++) { 

      // Issue Load Command per 4 words (128b)           
      soc_ddr_cmd.cmd_field.ddr_addr = ddr_addr+=16 ;
      soc_ddr_cmd.cmd_field.opc  = SOC_CMD_LOAD ;  
      *GPP_DDR_CMD_REG_ADDR = soc_ddr_cmd.cmd_word ; 
      
      unsigned int ddr_status = *GPP_DDR_STATUS_REG_ADDR ;  // TODO: Real Polling on operation done (need to add op_done status bit in hardware)
                                                            // However it seems like few cycles are needed , thats why this volatile access is at least needed.            
   
      if (do_print) bm_printf("DDR_LIB Message: Loading ");
      
      // Copy 4 words (128b) intermediate buffer to desired soc address
      for (int j=3;j>=0;j--) {                             
            unsigned int val = gpp_ddr_buf[(i*4)+j]    ;
            soc_start_addr[(i*4)+j] = val ;             
            if (do_print) bm_printf("%08X ",val) ;
      } 
      if (do_print) bm_printf("from SOC address %08X to DDR address %08X\n",&(soc_start_addr[i*4]),ddr_start_addr+(i*16)) ;
   }      
} 

//----------------------------------------------------------------------------------------
