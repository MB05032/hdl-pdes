// 16-tap transposed-form FIR filter, 12-bit samples, constant coefficients.
// A deep chain of adders with constant multipliers: strong producer->consumer
// structure along the tap chain.
module fir16 (
  input  wire        clk,
  input  wire        rst,
  input  wire [11:0] x,
  output reg  [27:0] y
);
  localparam integer N = 16;
  wire signed [11:0] c [0:N-1];
  assign c[0]=12'sd3;    assign c[1]=-12'sd11;  assign c[2]=12'sd29;   assign c[3]=-12'sd61;
  assign c[4]=12'sd113;  assign c[5]=-12'sd197; assign c[6]=12'sd389;  assign c[7]=12'sd1021;
  assign c[8]=12'sd1021; assign c[9]=12'sd389;  assign c[10]=-12'sd197;assign c[11]=12'sd113;
  assign c[12]=-12'sd61; assign c[13]=12'sd29;  assign c[14]=-12'sd11; assign c[15]=12'sd3;
  reg signed [11:0] xr;
  reg signed [27:0] z [0:N-1];
  integer k;
  always @(posedge clk) begin
    if (rst) begin
      xr <= 0; y <= 0;
      for (k = 0; k < N; k = k + 1) z[k] <= 0;
    end else begin
      xr <= x;
      for (k = 0; k < N-1; k = k + 1) z[k] <= z[k+1] + xr * c[k];
      z[N-1] <= xr * c[N-1];
      y <= z[0];
    end
  end
endmodule
