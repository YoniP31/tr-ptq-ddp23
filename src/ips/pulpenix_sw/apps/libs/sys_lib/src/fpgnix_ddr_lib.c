#include <spi.h>
#include <uart.h>
#include <bm_printf.h>

#define SPIM_CLK_MHZ 20 // Desired SPIM clock subject to integer divider rounding


typedef enum {SERVER_STORE=0, SERVER_LOAD=1} server_ddr_op_t ;  // MUST be same as on server side 

typedef enum {
    
    PSC_WR_MEM    = 0x2   , // write mem
    PSC_RD_MEM    = 0xB   , // read mem

    PSC_WR_R0_ENQ = 0x1   , // write reg0 control slave en qpi
    PSC_RD_R0_ENQ = 0x5   , // read reg0slave en qpi

    PSC_WR_R1_ND  = 0x11  , // write reg1 control slave number of dummies
    PSC_RD_R1_ND  = 0x7   , // read reg1 slave number of dummies

    PSC_WR_R2_WLL = 0x20  , // write reg2 wrap_length_low
    PSC_RD_R2_WLL = 0x21  , // read reg2 wrap_length_low

    PSC_WR_R3_WLH = 0x30  , // write reg3 wrap_length_high
    PSC_TD_R3_WLH = 0x31    // read reg3 wrap_length_high
   
} pulp_spi_slave_cmds_t ;

//-----------------------------------------------------

void spim_setup() {

  spi_setup_master();    //set io ctrl
   
  float sansa_clk_mhz      = (float)1000/(float)ATSPEED_CLK_PERIOD_NS ;
  int   spi_clk_divider    = (int)(sansa_clk_mhz/(float)SPIM_CLK_MHZ) ;
  float spi_actual_clk_mhz = sansa_clk_mhz/(float)spi_clk_divider ;
  
  bm_printf("Sansa Clock : %.1f MHz , SPI clock %.1f MHz, divider =%d\n\n",sansa_clk_mhz,spi_actual_clk_mhz,spi_clk_divider) ;
  
  spi_set_divider(spi_clk_divider) ;          
  spi_setup_dummy(33,0); // dummy_rd=33,dummy_wr=0 ; TODO: CHECK WHY NOT NEEDED IN WRITE     
}

//------------------------------------------------------

void spim_write(unsigned int address,  unsigned int data)  {
    
    int length ;
    int tmp_i ;

    spi_setup_cmd_addr(PSC_WR_MEM,8,address,32);  
    spi_set_datalen(32);    
    spi_start_transaction(SPI_CMD_WR,SPI_CSN0);        
    spi_write_fifo((int*)&data,32); 
    while ((spi_get_status() & 0xFFFF) != 1) ; // bm_printf("DBG POLLING wr\n") ;                  
}

//--------------------------------------------------------

unsigned int spim_read(unsigned int address)  {
    int read_val ;
    
    spi_setup_cmd_addr(PSC_RD_MEM, 8, address, 32);
    spi_set_datalen(32);        
    spi_start_transaction(SPI_CMD_RD, SPI_CSN0);
    while ((spi_get_status() & 0xFFFF) != 1) ; //bm_printf("DBG POLLING rd\n") ;
    spi_read_fifo(&read_val, 32);
    return (unsigned int)read_val ;       
}    

//--------------------------------------------------------

#define SPIM_MAX_WORDS_PER_CMD 8 // practically bounded by hardware BUFFER_DEPTH-1 of apb_spi_master.sv    
      
void spim_store_buf(volatile unsigned int* buf_array, unsigned int address, int num_words)  {

    int stored_word_cnt = 0 ;
    int buf_array_idx = 0 ;
    
    while (stored_word_cnt < num_words) {
        
      int remaining_words = num_words - stored_word_cnt ;
      int num_words_crnt_cmd = (remaining_words>=SPIM_MAX_WORDS_PER_CMD) ? SPIM_MAX_WORDS_PER_CMD : remaining_words  ;  
      
      spi_setup_cmd_addr(PSC_WR_MEM, 8, address, 32);
      spi_set_datalen(32*num_words_crnt_cmd);        
      spi_start_transaction(SPI_CMD_WR, SPI_CSN0);    
      spi_write_fifo((int*)(&(buf_array[buf_array_idx])),32*num_words_crnt_cmd); 
      while ((spi_get_status() & 0xFFFF) != 1) ; //bm_printf("DBG POLLING ssb\n")  ;        
      
      address += SPIM_MAX_WORDS_PER_CMD*4 ;
      stored_word_cnt += SPIM_MAX_WORDS_PER_CMD ;
      buf_array_idx+=num_words_crnt_cmd ;     
    }  
}   

//---------------------------------------------------------------------

void spim_load_buf(volatile unsigned int* buf_array, unsigned int address, int num_words)  {

    int loaded_word_cnt = 0 ;
    int buf_array_idx = 0 ;
    
    while (loaded_word_cnt < num_words) {
        
      int remaining_words = num_words - loaded_word_cnt ;
      
      //bm_printf("DBG spim_load_buf : remaining_words=%d num_words=%d loaded_word_cnt=%d\n", remaining_words,num_words,loaded_word_cnt) ;
      
      int num_words_crnt_cmd = (remaining_words>=SPIM_MAX_WORDS_PER_CMD) ? SPIM_MAX_WORDS_PER_CMD : remaining_words  ;  
        
      spi_setup_cmd_addr(PSC_RD_MEM, 8, address, 32);
      spi_set_datalen(32*num_words_crnt_cmd);        
      spi_start_transaction(SPI_CMD_RD, SPI_CSN0);
      while ((spi_get_status() & 0xFFFF) != 1) ; //bm_printf("DBG POLLING slb\n")  ;      
      spi_read_fifo((int*)(&(buf_array[buf_array_idx])), 32*num_words_crnt_cmd);
      address += SPIM_MAX_WORDS_PER_CMD*4 ;
      loaded_word_cnt += SPIM_MAX_WORDS_PER_CMD ;
      buf_array_idx+=num_words_crnt_cmd ;     
    }  
}   
//===============================================================================================

// FPGNIX DDR ACCESS OVER SPIM

#define FPGNIX_DDR_BUF_ADDR   0x0010e000 // Must be same as remote FPGNIX ddr_server.c !!!
#define FPGNIX_MSG_ADDR       0x0010e400 // Must be same as remote FPGNIX ddr_server.c !!!
#define FPGNIX_MSG_CMD_LEN    (FPGNIX_MSG_ADDR+4)
#define SERVER_DONE           0xFFFFFFFF
#define DDR_BUF_SIZE          1024       // DDR buffer size in bytes

//---------------------------------------------------------------------------

void ddr_store(volatile unsigned int* pnx_addr ,unsigned int ddr_addr, int num_words, char do_print) {
    
   // IMPORTANT NOTICE DDR is written in 4 words (16 bytes , 128 bits) chunks
   // 1. It is assumed that ddr_addr is quad word aligned meaning divides by 16.
   // 2. If num_words does not divide by 4 then unpredicted garbage round-up values are written to DDR to complete the quad-word chunk  
    

   // transfer data to fpgnix server ddr buffer 
   spim_store_buf(pnx_addr, FPGNIX_DDR_BUF_ADDR, num_words) ;
   
   // Request Server to actually store the buffer to ddr memory   
   spim_write(FPGNIX_MSG_ADDR,  ddr_addr);
   int num_ddr_transfer_words = (num_words%4)==0 ? num_words : num_words-(num_words%4)+4 ; // must divide by 4
   spim_write(FPGNIX_MSG_CMD_LEN, (SERVER_STORE<<16) + (num_ddr_transfer_words*4)); // upper half get command , lower length in bytes.
   
   unsigned int val ;
   while ((val = spim_read(FPGNIX_MSG_CMD_LEN))!=SERVER_DONE) {} // polling till changed by slave to SERVER_DONE
   if (do_print) bm_printf ("Received remote DONE indication\n",val);

   if (do_print) { 
       int num_do_print_lines = (num_words%4)==0 ? num_words : num_words-(num_words%4)+4  ; // Just to have aligned 4 words per line in print
       for  (int i=0;i<(num_ddr_transfer_words/4);i++) { 
         for (int j=3;j>=0;j--) bm_printf("%08X ",pnx_addr[i*4+j]) ;
         bm_printf("\n");
       }      
   } 


}  
//----------------------------------------------------------------------------------

void ddr_load(volatile unsigned int* pnx_addr ,unsigned int ddr_addr, int num_words, char do_print) {

  // IMPORTANT NOTICE DDR is read in 4 words (16 bytes , 128 bits) chunks granularity
  // It is assumed that ddr_addr is quad word aligned meaning divides by 16.

   
   // Request Server to actually load the buffer from ddr memory   
   spim_write(FPGNIX_MSG_ADDR,  ddr_addr);
   int num_ddr_transfer_words = (num_words%4)==0 ? num_words : num_words-(num_words%4)+4 ; // must divide by 4 , otherwise round up
   spim_write(FPGNIX_MSG_CMD_LEN, (SERVER_LOAD<<16) + (num_ddr_transfer_words*4)); // upper half get command , lower length in bytes.
   
   unsigned int val ;
   while ((val = spim_read(FPGNIX_MSG_CMD_LEN))!=SERVER_DONE) {} // polling till changed by slave to SERVER_DONE indicating DONE
   if (do_print) bm_printf ("Received remote DONE indication\n",val);

   // get data from server buffer over spi 
   spim_load_buf( pnx_addr, FPGNIX_DDR_BUF_ADDR, num_words) ;

   if (do_print) {           
       for  (int i=0;i<(num_ddr_transfer_words/4);i++) { 
         for (int j=3;j>=0;j--) bm_printf("%08X ",pnx_addr[(i*4)+j]) ; // we need to print lines from left to right
         bm_printf("\n");
       }      
   } 

}  
//----------------------------------------------------------------------------------

#define FILE_TO_DDR_BUF_NUM_WORDS 64  // must be multiple of 4
#define FILE_TO_DDR_BUF_NUM_BYTES (FILE_TO_DDR_BUF_NUM_WORDS*4)

//----------------------------------------------------------------------------------

void ddr_store_from_hex_file (int file_id, int num_bytes , unsigned int ddr_addr) {
  
  // IMPORTANT NOTICE DDR is written in 4 words (16 bytes , 128 bits) chunks granularity
  // 1. It is assumed that ddr_addr is quad word aligned meaning divides by 16.
  // 2. If num_byte does not divide by 16 then unpredicted garbage round-up values are written to DDR to complete the quad-word chunk  
    
  char do_print = 0 ;
      
  unsigned char buf [FILE_TO_DDR_BUF_NUM_BYTES+4] ; // +4 safety alignment overflow

    
  int num_bytes_loaded = 0 ;  // Number of bytes loaded so far
  int itr_num_bytes_transfer = 0 ; // current iteration number of bytes to transfer
  
  while (1) { // will break on completion 
  
   if ((num_bytes_loaded+FILE_TO_DDR_BUF_NUM_BYTES) <= num_bytes) itr_num_bytes_transfer = FILE_TO_DDR_BUF_NUM_BYTES ;
   else itr_num_bytes_transfer = num_bytes - num_bytes_loaded ;

   bm_start_soc_load_hex_file (file_id, itr_num_bytes_transfer, buf, 1) ;
   
   int num_loaded = 0 ; // loop till transfer to buffer done , non 0 indicates completion.
   while (num_loaded==0){
	  num_loaded = bm_check_soc_load_hex_file () ; // num_loaded!=0 indicates completion.
   }
    
   int itr_num_words_transfer = (itr_num_bytes_transfer%4)==0 ? itr_num_bytes_transfer/4 : (itr_num_bytes_transfer/4)+1 ; // Round up number of words

   ddr_store((unsigned int *)buf, ddr_addr, itr_num_words_transfer , do_print) ;  
      
   num_bytes_loaded += itr_num_words_transfer*4 ;
   ddr_addr += itr_num_words_transfer*4 ; 
      
   if (num_bytes_loaded >= num_bytes) break ;  
  
  }
  //bm_quit_app() ;   // TMP DBG
}

//----------------------------------------------------------------------------------------

// Mostly for testing load

void ddr_dump_to_hex_file (int file_id, int num_bytes , unsigned int ddr_addr, int num_bytes_per_first_line, int num_bytes_per_non_first_line) {
  
  char do_print = 0 ; 
    
  unsigned char buf [FILE_TO_DDR_BUF_NUM_BYTES] ; 
  
  unsigned int * buf_word_addr = (unsigned int *)buf ;
  
  int is_first_line = 1 ;
  int idx_within_line = 0 ;
  
  int byte_idx=0; // byte index with in current iteration buffer
  int num_bytes_dumped = 0 ;  // Number of total bytes dumped so far
  
  char ms_hex_val, ls_hex_val ;
  char ms_hex_char, ls_hex_char ;
  
  ddr_load(buf_word_addr, ddr_addr, FILE_TO_DDR_BUF_NUM_WORDS , do_print) ; // Load from file into intermediate buffer

  bm_access_file(file_id) ;  
   
  while (1) { // will break when done dumping
     
      ms_hex_val = buf[byte_idx]/16  ;
      ms_hex_char = ms_hex_val < 10 ? '0'+ms_hex_val : 'a'+(ms_hex_val-10) ;
      if (ms_hex_char=='0') ms_hex_char=' ' ;
	  uart_sendchar(ms_hex_char);    
      
      ls_hex_val = buf[byte_idx]%16   ; 
      ls_hex_char = ls_hex_val < 10 ? '0'+ls_hex_val : 'a'+(ls_hex_val-10) ;
	  uart_sendchar(ls_hex_char);    
      
      byte_idx++ ;
      num_bytes_dumped++ ;  
      
      idx_within_line ++ ;
      
      if (num_bytes_dumped == num_bytes) {
         uart_sendchar('\n'); ;
         break ;         
      }
      
      if (is_first_line) {
         if (idx_within_line==num_bytes_per_first_line) {
           uart_sendchar('\n');
           idx_within_line = 0 ;
            is_first_line = 0 ;
         }    
         else uart_sendchar(' ');        
      } else {
          if (idx_within_line==num_bytes_per_non_first_line) {
              uart_sendchar('\n');
              idx_within_line = 0 ;
          }
          else uart_sendchar(' ');             
      }
      
      if (byte_idx==FILE_TO_DDR_BUF_NUM_BYTES) {
         ddr_addr += FILE_TO_DDR_BUF_NUM_BYTES ;
         if (do_print) bm_access_file(-1) ;   // return to default stdio for ddr_load prints
         ddr_load(buf_word_addr, ddr_addr, FILE_TO_DDR_BUF_NUM_WORDS , do_print) ; 
         if (do_print) bm_access_file(file_id) ;  // return to source access
         byte_idx = 0 ;
      }  
  }
  
  bm_access_file(-1) ;   // return to default stdio  
    
}

//----------------------------------------------------------------------------------------







