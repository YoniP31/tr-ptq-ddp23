#include <ddp23_libs.h>

// fpgnix_gpp regs address map  
 
#define GPP_FPGNIX_START_ADDR 0x1A300000
 
#define GPP_DDR_CMD_REG_ADDR    (volatile unsigned int *)(GPP_FPGNIX_START_ADDR + 4)    
#define GPP_DDR_STATUS_REG_ADDR (volatile unsigned int *)(GPP_FPGNIX_START_ADDR + 8)      
#define GPP_DDR_BUF_START_ADDR  (volatile unsigned int *)(GPP_FPGNIX_START_ADDR + 0x1000)

// Should correspond to .../ips/ddr/ddr2_read_wite.v 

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


// TEST DDR Address/Data defines

#define DDR_ADDR 0x00400000
#define DDR_DATA_1 0xAAAAAAA0

int main() {
  int i;
 printf("\n\nHELLO VIDEO CLIP COMPRESS\n\n");    
 
 // TMP TEST
  
 soc_ddr_cmd_t soc_ddr_cmd ; 
 volatile unsigned int * gpp_ddr_buf =  GPP_DDR_BUF_START_ADDR ;
 
 
 // Polling till DDR is ready
 int pol_max_itr = 100 ; // Timeout num iterations
 int itr_cnt = 0 ;
 unsigned int ddr_status = DDR_INIT ;
 while ((itr_cnt++<pol_max_itr) && (ddr_status==DDR_INIT)) {
     ddr_status = *GPP_DDR_STATUS_REG_ADDR ;
     bm_printf("itr#%d : GPP_DDR_STATUS_REG = %08x\n", itr_cnt, ddr_status) ;     
 }
 
 
#define NUM_LINES (192*(256/(128/8)))

  bm_printf("START\n");
 // Writing to buffer 
 for (int line=0;line<NUM_LINES;line++) {
   for (int i=0;i<4;i++) {
      unsigned int val = DDR_DATA_1 + (line*4)+i ;
      gpp_ddr_buf[i] = val ;
      //bm_printf("Writing %08X to gpp_ddr_buf[%d] , PA=%08X\n",val,i,&(gpp_ddr_buf[i])) ; 
   }

   soc_ddr_cmd.cmd_field.ddr_addr = DDR_ADDR+line ; 
   soc_ddr_cmd.cmd_field.opc  = SOC_CMD_STORE ; 
   
   //bm_printf("Writing STORE_CMD to GPP_DDR_CMD_REG ; ddr address %08X\n",DDR_ADDR+line) ; 
   *GPP_DDR_CMD_REG_ADDR = soc_ddr_cmd.cmd_word ; 
 }
 bm_printf("DONE WRITE\n");
 // Loading Buffer from DDR address DDR_ADDR
 for (int line=0;line<NUM_LINES;line++) {
     
   soc_ddr_cmd.cmd_field.ddr_addr = DDR_ADDR+line ; 
   soc_ddr_cmd.cmd_field.opc  = SOC_CMD_LOAD ; 
   
   //bm_printf("Writing LOAD_CMD to GPP_DDR_CMD_REG ; ddr address %08X\n",DDR_ADDR+line) ; 
   *GPP_DDR_CMD_REG_ADDR = soc_ddr_cmd.cmd_word ; 
   
   
   // TEST Reading from buffer
   for (int i=0;i<4;i++) {
      unsigned int val = gpp_ddr_buf[i]  ;
      //bm_printf("Reading %08X from gpp_ddr_buf[%d] , PA=%08X\n",val,i,&(gpp_ddr_buf[i])) ; 
   }
 }
 bm_printf("DONE READ\n");
 sim_finish();
 return 0;
}
