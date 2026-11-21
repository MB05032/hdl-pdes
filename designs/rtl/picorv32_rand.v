// picorv32 (RV32IM, barrel shifter) fed a stream of random *valid* instructions.
// Each fetch returns a randomly chosen OP-IMM / OP (incl. MUL/DIV) / LUI / LW / SW
// instruction built from random input bits, so the core never traps and keeps its
// register file, ALU, shifter, and multiply/divide units busy.
module picorv32_rand (
  input  wire        clk,
  input  wire        resetn,
  input  wire [31:0] rnd,        // random instruction fields
  input  wire [2:0]  cls,        // random instruction class
  input  wire [31:0] load_data,  // random data returned for loads
  input  wire        ready,      // random memory wait states
  output wire        mem_valid,
  output wire [31:0] mem_addr,
  output wire [31:0] mem_wdata,
  output wire [3:0]  mem_wstrb,
  output wire        trap
);
  wire mem_instr;
  wire [2:0] f3 = rnd[14:12];
  wire shift = (f3 == 3'b001) || (f3 == 3'b101);
  wire [6:0] f7_imm = shift ? {1'b0, rnd[30] & (f3 == 3'b101), 5'b0} : rnd[31:25];
  wire [6:0] f7_op  = rnd[29] ? 7'b0000001 :
                      ((f3 == 3'b000 || f3 == 3'b101) ? {1'b0, rnd[30], 5'b0} : 7'b0);
  reg [31:0] insn;
  always @(*) begin
    case (cls)
      3'd0, 3'd1, 3'd2: insn = {f7_imm, rnd[24:20], rnd[19:15], f3, rnd[11:7], 7'b0010011};
      3'd3, 3'd4:       insn = {f7_op, rnd[24:20], rnd[19:15], f3, rnd[11:7], 7'b0110011};
      3'd5:             insn = {rnd[31:12], rnd[11:7], 7'b0110111};
      3'd6:             insn = {rnd[31:22], 2'b00, 5'd0, 3'b010, rnd[11:7], 7'b0000011};
      default:          insn = {rnd[31:25], rnd[24:20], 5'd0, 3'b010, rnd[11:9], 2'b00, 7'b0100011};
    endcase
  end
  picorv32 #(
    .ENABLE_MUL(1), .ENABLE_DIV(1), .BARREL_SHIFTER(1),
    .CATCH_MISALIGN(0), .CATCH_ILLINSN(0), .ENABLE_IRQ(0), .ENABLE_COUNTERS(1)
  ) cpu (
    .clk(clk), .resetn(resetn), .trap(trap),
    .mem_valid(mem_valid), .mem_instr(mem_instr), .mem_ready(ready & mem_valid),
    .mem_addr(mem_addr), .mem_wdata(mem_wdata), .mem_wstrb(mem_wstrb),
    .mem_rdata(mem_instr ? insn : load_data),
    .pcpi_wr(1'b0), .pcpi_rd(32'b0), .pcpi_wait(1'b0), .pcpi_ready(1'b0), .irq(32'b0)
  );
endmodule
