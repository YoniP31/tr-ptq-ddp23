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

#define DDR_ADDR_1 0x00400000
#define DDR_DATA_1 0xAAAAAAA0

#define DDR_ADDR_2 0x00800000
#define DDR_DATA_2 0xBBBBBBB0


int main() {
  int i;
 printf("\n\nHELLO DDR\n\n");    
 
 // TMP TEST
  
 soc_ddr_cmd_t soc_ddr_cmd ; 
 unsigned int* gpp_ddr_buf ;
 gpp_ddr_buf = (unsigned int *) GPP_DDR_BUF_START_ADDR ;
 
 
 // Polling till DDR is ready
 int pol_max_itr = 100 ; // Timeout num iterations
 int itr_cnt = 0 ;
 unsigned int ddr_status = DDR_INIT ;
 while ((itr_cnt++<pol_max_itr) && (ddr_status==DDR_INIT)) {
     ddr_status = *GPP_DDR_STATUS_REG_ADDR ;
     bm_printf("itr#%d : GPP_DDR_STATUS_REG = %08x\n", itr_cnt, ddr_status) ;     
 }
 
 
 // TEST STORE_CMD

 // Writing to buffer
 for (int i=0;i<4;i++) {
    unsigned int val = DDR_DATA_1 + i ;
    gpp_ddr_buf[i] = val ;
    bm_printf("Writing %08X to gpp_ddr_buf[%d] , PA=%08X\n",val,i,&(gpp_ddr_buf[i])) ; 
 }

// Storing Buffer to DDR address DDR_ADDR_1
 soc_ddr_cmd.cmd_field.ddr_addr = DDR_ADDR_1 ; // TMP
 soc_ddr_cmd.cmd_field.opc  = SOC_CMD_STORE ; 

 bm_printf("Writing STORE_CMD to GPP_DDR_CMD_REG ; ddr address %08X\n",DDR_ADDR_1) ; 
 *GPP_DDR_CMD_REG_ADDR = soc_ddr_cmd.cmd_word ; // TMP

// Writing to buffer
 for (int i=0;i<4;i++) {
    unsigned int val = DDR_DATA_2 + i ;
    gpp_ddr_buf[i] = val ;
    bm_printf("Writing %08X to gpp_ddr_buf[%d] , PA=%08X\n",val,i,&(gpp_ddr_buf[i])) ; 
 }

 // Storing Buffer to DDR address DDR_ADDR_2
 soc_ddr_cmd.cmd_field.ddr_addr = DDR_ADDR_2 ; 
 soc_ddr_cmd.cmd_field.opc  = SOC_CMD_STORE ; 

 bm_printf("Writing STORE_CMD to GPP_DDR_CMD_REG ; ddr address %08X\n",DDR_ADDR_2) ; 
 *GPP_DDR_CMD_REG_ADDR = soc_ddr_cmd.cmd_word ; 


// Loading Buffer from DDR address DDR_ADDR_1
 soc_ddr_cmd.cmd_field.ddr_addr = DDR_ADDR_1 ; 
 soc_ddr_cmd.cmd_field.opc  = SOC_CMD_LOAD ; 

 bm_printf("Writing LOAD_CMD to GPP_DDR_CMD_REG ; ddr address %08X\n",DDR_ADDR_1) ; 
 *GPP_DDR_CMD_REG_ADDR = soc_ddr_cmd.cmd_word ; 


 // TEST Reading from buffer
 for (int i=0;i<4;i++) {
    unsigned int val = gpp_ddr_buf[i]  ;
    bm_printf("Reading %08X from gpp_ddr_buf[%d] , PA=%08X\n",val,i,&(gpp_ddr_buf[i])) ; 
 }


// Loading Buffer from DDR address DDR_ADDR_2
 soc_ddr_cmd.cmd_field.ddr_addr = DDR_ADDR_2 ; 
 soc_ddr_cmd.cmd_field.opc  = SOC_CMD_LOAD ; 

 bm_printf("Writing LOAD_CMD to GPP_DDR_CMD_REG ; ddr address %08X\n",DDR_ADDR_2) ; 
 *GPP_DDR_CMD_REG_ADDR = soc_ddr_cmd.cmd_word ; 


 // TEST Reading from buffer
 for (int i=0;i<4;i++) {
    unsigned int val = gpp_ddr_buf[i]  ;
    bm_printf("Reading %08X from gpp_ddr_buf[%d] , PA=%08X\n",val,i,&(gpp_ddr_buf[i])) ; 
 }
 
 sim_finish();
 return 0;
}
