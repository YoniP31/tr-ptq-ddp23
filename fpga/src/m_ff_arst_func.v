
module m_ff_arst_func( input CK, input RN, input D, output reg Q);

    always @(posedge CK or negedge RN)
        if (!RN)
            Q <= 1'b0;
        else
            Q <= D;

endmodule
