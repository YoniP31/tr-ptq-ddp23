#include <ddp23_libs.h>

int main() {
    
 printf("\n\nHELLO DDR\n\n");    
 
 init_ddr() ;
 
  int          store_src_file_id ;
  int          dump_dst_file_id ;
  int          num_bytes = 2 ;
  unsigned int ddr_addr = 0 ; 

  unsigned int ddr_hex_inF  = bm_fopen_r("app_src_dir/ddr_hex_in.txt") ;  
  unsigned int ddr_hex_outF = bm_fopen_w("app_src_dir/ddr-hex_out.txt") ;
  
  void ddr_store_from_hex_file (ddr_hex_inF,num_bytes,ddr_addr);
    
  int num_dump_bytes_per_first_line = 8 ; 
  int num_dump_bytes_per_non_first_line = 8 ;
  
  void ddr_dump_to_hex_file (ddr_hex_outF, num_bytes , ddr_addr, 
                             num_dump_bytes_per_first_line, 
                             num_dump_bytes_per_non_first_line) ;

 return 0;
 
 
}
