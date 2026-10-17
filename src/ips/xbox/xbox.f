$PULP_ENV/src/ips/xbox/xbox.sv
$PULP_ENV/src/ips/xbox/xbox_mfarm.sv
$PULP_ENV/src/ips/xbox/xbox_xfarm.sv
$PULP_ENV/src/ips/xbox/xbox_xlr_aa.sv
$PULP_ENV/src/ips/xbox/xbox_xlr_dmy1.sv
$PULP_ENV/src/ips/xbox/xbox_xlr_dmy2.sv
$PULP_ENV/src/ips/xbox/xbox_xlr_dmy3.sv
$PULP_ENV/src/ips/xbox/xbox_xlr_swiglu.sv
$PULP_ENV/src/ips/xbox/xbox_xlr_trsoc.sv
$PULP_ENV/src/ips/xbox/xbox_xlr_dma.sv

// tr_ptq shared submodules (used by both tr_swiglu and tr_soc_top_int)
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/peripheral_modules/alpha_stabilizer.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/peripheral_modules/sigma_rom.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/peripheral_modules/recip_rom.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/peripheral_modules/piped_max.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/peripheral_modules/scalar_sub.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/peripheral_modules/shared_lut_rom.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/peripheral_modules/symmetry_modifier.sv
$PULP_ENV/src/ips/tr_ptq/rtl_baseline/tr_baseline/vec_mul.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/tr_backbone/post_ln_modifier.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/tr_backbone/pre_ln_modifier.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/tr_backbone/quadratic_divider.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/tr_backbone/round.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/tr_backbone/tr_backbone_wrapper.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/tr_backbone/tr_exp_alu.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/tr_backbone/tr_ln_alu.sv
$PULP_ENV/src/ips/tr_ptq/rtl_baseline/tr_baseline/tr_swiglu.sv

// tr_soc_top_int dependencies (XLR2)
$PULP_ENV/src/ips/tr_ptq/rtl_soc/mult_engines/mac_array_engine.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/mult_engines/vec_mul_array_engine.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/mult_engines/vecmul_out_cast.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/dot_product_engine/dot_product_engine.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_nonlinear_vpu/tr_nonlinear_vpu.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/requantize_engine/requantize_engine_int.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_soc_ctrl/tr_soc_ctrl_int.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_matmul_ctrl.sv
$PULP_ENV/src/ips/tr_ptq/rtl_soc/tr_soc_top_int.sv
