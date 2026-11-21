// NxN output-stationary systolic array (8-bit operands, 24-bit accumulators).
// A values flow left to right and B values top to bottom, one PE per cycle; every PE
// multiplies and accumulates every cycle, and accumulators clear every 64 cycles.
// Each row's accumulators are XOR-reduced to an output so that all state is observable.
module systolic_array #(parameter N = 8) (
  input  wire            clk,
  input  wire            rst,
  input  wire [8*N-1:0]  a_in,    // row i operand at [8*i +: 8]
  input  wire [8*N-1:0]  b_in,    // column j operand at [8*j +: 8]
  output reg  [24*N-1:0] row_sig  // row i signature at [24*i +: 24]
);
  reg  [8*N*N-1:0]  a, b;
  reg  [24*N*N-1:0] acc;
  reg  [5:0] cnt;
  wire clr = cnt == 6'd63;
  always @(posedge clk) cnt <= rst ? 6'd0 : cnt + 6'd1;
  genvar i, j;
  generate for (i = 0; i < N; i = i + 1) begin : row
    for (j = 0; j < N; j = j + 1) begin : col
      localparam K = i * N + j;
      wire [7:0] a_src = (j == 0) ? a_in[8*i +: 8] : a[8*(K-1) +: 8];
      wire [7:0] b_src = (i == 0) ? b_in[8*j +: 8] : b[8*(K-N) +: 8];
      wire [15:0] prod = a[8*K +: 8] * b[8*K +: 8];
      always @(posedge clk) begin
        if (rst) begin
          a[8*K +: 8] <= 8'd0; b[8*K +: 8] <= 8'd0; acc[24*K +: 24] <= 24'd0;
        end else begin
          a[8*K +: 8] <= a_src;
          b[8*K +: 8] <= b_src;
          acc[24*K +: 24] <= clr ? 24'd0 : acc[24*K +: 24] + {8'd0, prod};
        end
      end
    end
  end endgenerate
  integer r, c;
  always @(*) begin
    row_sig = 0;
    for (r = 0; r < N; r = r + 1)
      for (c = 0; c < N; c = c + 1)
        row_sig[24*r +: 24] = row_sig[24*r +: 24] ^ acc[24*(r*N + c) +: 24];
  end
endmodule
