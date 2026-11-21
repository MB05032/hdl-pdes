// 32 independent CRC-32 engines, each consuming one byte per clock.
// Embarrassingly parallel: an ideal partitioner cuts no nets at all.
module crc_bank #(parameter integer CH = 32) (
  input  wire            clk,
  input  wire            rst,
  input  wire [8*CH-1:0] din,
  input  wire [CH-1:0]   en,
  output wire [32*CH-1:0] crc
);
  function [31:0] crc32_byte(input [31:0] c, input [7:0] d);
    integer j; reg [31:0] r;
    begin
      r = c;
      for (j = 0; j < 8; j = j + 1)
        r = (r[0] ^ d[j]) ? ((r >> 1) ^ 32'hEDB88320) : (r >> 1);
      crc32_byte = r;
    end
  endfunction
  genvar i;
  generate for (i = 0; i < CH; i = i + 1) begin : ch
    reg [31:0] state;
    always @(posedge clk) begin
      if (rst) state <= 32'hFFFFFFFF;
      else if (en[i]) state <= crc32_byte(state, din[8*i +: 8]);
    end
    assign crc[32*i +: 32] = ~state;
  end endgenerate
endmodule
