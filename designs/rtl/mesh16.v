// The 16x16 systolic array of systolic16.v with every processing element an instance of its own:
// 256 equal, small instances of one parent, each connected to its neighbours only.
module mesh_pe (
  input  wire        clk,
  input  wire        rst,
  input  wire        clr,
  input  wire [7:0]  a_in,
  input  wire [7:0]  b_in,
  output reg  [7:0]  a,
  output reg  [7:0]  b,
  output reg  [23:0] acc
);
  wire [15:0] prod = a * b;
  always @(posedge clk) begin
    if (rst) begin
      a <= 8'd0; b <= 8'd0; acc <= 24'd0;
    end else begin
      a <= a_in;
      b <= b_in;
      acc <= clr ? 24'd0 : acc + {8'd0, prod};
    end
  end
endmodule

module mesh16 (
  input  wire          clk,
  input  wire          rst,
  input  wire [127:0]  a_in,
  input  wire [127:0]  b_in,
  output wire [383:0]  row_sig
);
  localparam N = 16;
  wire [7:0]  a   [0:N*N-1];
  wire [7:0]  b   [0:N*N-1];
  wire [23:0] acc [0:N*N-1];
  reg  [5:0]  cnt;
  wire clr = cnt == 6'd63;
  always @(posedge clk) cnt <= rst ? 6'd0 : cnt + 6'd1;
  genvar i, j;
  generate for (i = 0; i < N; i = i + 1) begin : row
    wire [24*N-1:0] x;                          // x[j]: the accumulators 0..j of the row, xored
    for (j = 0; j < N; j = j + 1) begin : col
      mesh_pe pe (
        .clk(clk), .rst(rst), .clr(clr),
        .a_in(j == 0 ? a_in[8*i +: 8] : a[i*N + (j == 0 ? 0 : j - 1)]),
        .b_in(i == 0 ? b_in[8*j +: 8] : b[(i == 0 ? 0 : i - 1)*N + j]),
        .a(a[i*N + j]), .b(b[i*N + j]), .acc(acc[i*N + j]));
      assign x[24*j +: 24] = j == 0 ? acc[i*N] : x[24*(j == 0 ? 0 : j - 1) +: 24] ^ acc[i*N + j];
    end
    assign row_sig[24*i +: 24] = x[24*(N-1) +: 24];
  end endgenerate
endmodule
