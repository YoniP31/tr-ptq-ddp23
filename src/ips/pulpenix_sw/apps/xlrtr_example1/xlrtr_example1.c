#include <ddp23_libs.h>

int main() {

  bm_printf("\nHello Accelerator Simple Example #1\n");   

  unsigned int hex_inF     = bm_fopen_r("app_src_dir/hex_in.txt") ;  

  #define VEC_SIZE 4
  unsigned char bytes_vec1[VEC_SIZE] ;
  
  bm_load_hex_file (hex_inF,VEC_SIZE,bytes_vec1); // load vec1 byte from hex file
  bm_printf("vec1 =    ["); for (int i=0;i<VEC_SIZE;i++) bm_printf("%2x ",bytes_vec1[i]); bm_printf("]\n");

  int start_cycle,end_cycle ; 

  //-----------------------------------------------------------------------

  // Count "1" bits in input vector
  int bit_is_one_cnt = 0 ;
  char bit_is_one ;

  ENABLE_CYCLE_COUNT ; // Enable the cycle counter
  RESET_CYCLE_COUNT  ; // Reset counter to ensure 32 bit counter does not wrap in-between start and end. 
  
  GET_CYCLE_COUNT_START(start_cycle) ;   

  int i,j ; 
  for (i=0;i<VEC_SIZE;i++) 
     for (j=0;j<8;j++) {
       bit_is_one = (((bytes_vec1[i]>>j)%2)==1) ;
       if (bit_is_one) bit_is_one_cnt++ ; 
     }

  GET_CYCLE_COUNT_END(end_cycle) ;

  int cycle_cnt = end_cycle-start_cycle ;
  
  bm_printf("count of one bits is %d\n",bit_is_one_cnt); 

  bm_printf("Took %d cycles to calculate max_vec\n",cycle_cnt,VEC_SIZE);

  bm_fclose(hex_inF);  

  sim_finish();  
  return 0;
}
