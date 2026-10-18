#ifndef HOST_DDR_LIB_H
#define HOST_DDR_LIB_H
/* Host stand-ins for ddr_lib: the "DDR" is a byte buffer loaded from a file (see tr_host_ddr_open_*). */
char init_ddr(void);
void store_to_ddr(volatile unsigned int *soc_start_addr, volatile unsigned int ddr_start_addr, int num_words, char do_print);
void load_from_ddr(volatile unsigned int *soc_start_addr, volatile unsigned int ddr_start_addr, int num_words, char do_print);
int  tr_host_ddr_open_bin(const char *path);    /* raw image (export_fw_model.py) */
int  tr_host_ddr_open_hex(const char *path);    /* $readmemh image of the simulator (first line is the +16 padding line) */
#endif
