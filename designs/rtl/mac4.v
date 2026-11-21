// Four parallel 16x16 multiply-accumulate lanes with registered inputs.
// Arithmetic-heavy, high switching activity, lanes are independent.
module mac4 (
  input  wire        clk,
  input  wire        rst,
  input  wire [15:0] a0, b0, a1, b1, a2, b2, a3, b3,
  input  wire        clr,
  output wire [39:0] acc0, acc1, acc2, acc3
);
  reg [15:0] ra [0:3];
  reg [15:0] rb [0:3];
  reg [31:0] prod [0:3];
  reg [39:0] acc [0:3];
  wire [15:0] ia [0:3];
  wire [15:0] ib [0:3];
  assign ia[0]=a0; assign ia[1]=a1; assign ia[2]=a2; assign ia[3]=a3;
  assign ib[0]=b0; assign ib[1]=b1; assign ib[2]=b2; assign ib[3]=b3;
  genvar i;
  generate for (i = 0; i < 4; i = i + 1) begin : lane
    always @(posedge clk) begin
      if (rst) begin
        ra[i] <= 0; rb[i] <= 0; prod[i] <= 0; acc[i] <= 0;
      end else begin
        ra[i]   <= ia[i];
        rb[i]   <= ib[i];
        prod[i] <= ra[i] * rb[i];
        acc[i]  <= clr ? 40'd0 : acc[i] + {8'd0, prod[i]};
      end
    end
  end endgenerate
  assign acc0 = acc[0]; assign acc1 = acc[1]; assign acc2 = acc[2]; assign acc3 = acc[3];
endmodule
