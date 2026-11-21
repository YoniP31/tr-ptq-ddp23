# Host build of the Llama firmware against the software XLR2 model (docs/platform/apps.md, "Host build").
#   make test      build and run the existing firmware tests natively (they must print the same results as in RTL simulation)
#   make llama     build the real-model driver (llama_host)
# Float semantics: IEEE float32 with no contraction or fast-math, like the RV32 soft-float of the target.
ROOT   := $(abspath ../../../..)
APPS   := ../apps
LIB    := $(APPS)/libs/tr_tensor_lib
EMU    := $(ROOT)/src/ips/tr_ptq/emulation
BUILD  := build
CFLAGS := -O2 -std=gnu11 -ffp-contract=off -fno-fast-math -DTR_HOST_MODEL -Wall -Wno-unused-function -Wno-unused-variable -Wno-missing-braces \
          -I. -Iinclude -I$(LIB)
# EXTRA adds compile flags, e.g. make BUILD=build_long EXTRA=-DTR_ATTN_MAX_SEQ=2112 llama  (contexts longer than the default 1024)
CFLAGS += $(EXTRA)
CXXFLAGS := -O2 -std=c++17 -ffp-contract=off -DTR_HOST_MODEL -I. -Iinclude -I$(EMU) -I$(EMU)/mock_cuda

TESTS := llama_rmsnorm_test llama_swiglu_test llama_softmax_test llama_attn_test llama_attention_test matmul_raw_test llama_layer_test llama_layer_ddr_test

$(BUILD)/%.o: $(LIB)/%.c | $(BUILD)
	$(CC) $(CFLAGS) -c $< -o $@
$(BUILD)/tr_host_model.o: tr_host_model.cpp | $(BUILD)
	$(CXX) $(CXXFLAGS) -c $< -o $@
$(BUILD)/libtrhost.a: $(BUILD)/tr_tensor.o $(BUILD)/tr_llama.o $(BUILD)/tr_host_model.o
	ar rcs $@ $^
$(BUILD):
	mkdir -p $(BUILD)

.SECONDEXPANSION:
$(addprefix $(BUILD)/,$(TESTS)): $(BUILD)/%: $(APPS)/$$*/$$*.c $(BUILD)/libtrhost.a
	$(CC) $(CFLAGS) -I$(APPS)/$* $< $(BUILD)/libtrhost.a -lstdc++ -lm -o $@

FWDIR ?= $(ROOT)/tools/data/llama32_1b/fw   # make FWDIR=<dir of model_layout.h> BUILD=build_3b llama (one build directory per model: the layout is compiled in)
llama: $(BUILD)/llama_host
$(BUILD)/llama_host: llama_host.c $(BUILD)/libtrhost.a $(FWDIR)/model_layout.h
	$(CC) $(CFLAGS) -I$(FWDIR) $< $(BUILD)/libtrhost.a -lstdc++ -lm -o $@

test: $(addprefix $(BUILD)/,$(TESTS))
	@for t in $(TESTS); do echo "== $$t"; \
	  TR_HOST_DDR_HEX=$(APPS)/$$t/ddr_sim_mem.hex $(BUILD)/$$t | grep -E "PASS|FAIL|RESULTS|failed" ; done

clean:
	rm -rf $(BUILD)
