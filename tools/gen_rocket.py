#!/usr/bin/env python3
"""Self-contained harness for pre-generated multicore Rocket Chip (LiteX configurations,
designs/third_party/rocket/fetch.sh): designs/rtl/rocket_harness.v + rocket_<cfg>.v.

The harness is synthesizable Verilog, so the whole system (SoC + memory + boot stub)
has only clock and reset as inputs and runs under every flow (monolithic Verilator,
tools/gsplit.py partitions):
  * The Rocket boot ROM jumps to the MMIO port (0x10000000). A 3-instruction stub there
    jumps to memory at 0x80000000.
  * An AXI4 memory model (64 KiB, one burst at a time per direction, LAT cycles of read
    latency) holds the workload below.
  * Writes to the MMIO port are accepted and exposed as primary outputs, as are the
    memory port's request handshakes, so runs can be compared cycle by cycle.

Workload, every hart (a0 = mhartid from the boot ROM): an endless loop over a private
1 KiB array (xorshift, load-add-store), then an atomic add to a shared counter
(coherence traffic through the broadcast hub) and an uncached store of its running sum
to MMIO 0x10000100 + 8*hartid.

usage: tools/gen_rocket.py            (writes the harness and the rocket_s4 / rocket_s8 tops)
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RTL = os.path.join(ROOT, "designs", "rtl")
CONFIGS = {"rocket_s4": ("small_4_1", 4), "rocket_s8": ("small_8_1", 8)}

REG = {f"x{i}": i for i in range(32)}
REG.update(zero=0, ra=1, sp=2, gp=3, tp=4, t0=5, t1=6, t2=7, s0=8, s1=9, a0=10, a1=11, a2=12,
           a3=13, a4=14, a5=15, a6=16, a7=17, s2=18, s3=19, s4=20, s5=21, t3=28, t4=29, t5=30, t6=31)


def assemble(src):
    """A tiny RV64 assembler for the instructions the workload uses."""
    lines = [ln.split("#")[0].strip() for ln in src.strip().splitlines()]
    lines = [ln for ln in lines if ln]
    labels, pc = {}, 0
    for ln in lines:
        if ln.endswith(":"):
            labels[ln[:-1]] = pc
        else:
            pc += 4
    out, pc = [], 0

    def r(x):
        return REG[x.strip()]

    def imm(x, here):
        x = x.strip()
        return labels[x] - here if x in labels else int(x, 0)

    def I(op, f3, rd, rs1, im):
        return ((im & 0xfff) << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | op

    def R(op, f3, f7, rd, rs1, rs2):
        return (f7 << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | op

    def S(f3, rs1, rs2, im):
        return (((im >> 5) & 0x7f) << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | ((im & 0x1f) << 7) | 0x23

    def B(f3, rs1, rs2, im):
        return ((((im >> 12) & 1) << 31) | (((im >> 5) & 0x3f) << 25) | (rs2 << 20) | (rs1 << 15) |
                (f3 << 12) | (((im >> 1) & 0xf) << 8) | (((im >> 11) & 1) << 7) | 0x63)

    def mem(a):            # "off(reg)"
        off, rg = a.rstrip(")").split("(")
        return int(off or "0", 0), r(rg)
    for ln in lines:
        if ln.endswith(":"):
            continue
        op, _, rest = ln.partition(" ")
        a = [x.strip() for x in rest.split(",")] if rest else []
        alu_i = {"addi": 0, "xori": 4, "andi": 7, "ori": 6}
        alu_r = {"add": (0, 0), "sub": (0, 0x20), "xor": (4, 0), "and": (7, 0), "or": (6, 0), "mul": (0, 1)}
        if op in alu_i:
            w = I(0x13, alu_i[op], r(a[0]), r(a[1]), imm(a[2], pc))
        elif op in ("slli", "srli"):
            w = I(0x13, 1 if op == "slli" else 5, r(a[0]), r(a[1]), int(a[2], 0) & 0x3f)
        elif op in alu_r:
            f3, f7 = alu_r[op]
            w = R(0x33, f3, f7, r(a[0]), r(a[1]), r(a[2]))
        elif op == "auipc":
            w = ((int(a[1], 0) & 0xfffff) << 12) | (r(a[0]) << 7) | 0x17
        elif op == "ld":
            o, b = mem(a[1])
            w = I(0x03, 3, r(a[0]), b, o)
        elif op == "sd":
            o, b = mem(a[1])
            w = S(3, b, r(a[0]), o)
        elif op in ("beq", "bne", "blt", "bge"):
            w = B({"beq": 0, "bne": 1, "blt": 4, "bge": 5}[op], r(a[0]), r(a[1]), imm(a[2], pc))
        elif op == "j":
            im = imm(a[0], pc)
            w = ((((im >> 20) & 1) << 31) | (((im >> 1) & 0x3ff) << 21) | (((im >> 11) & 1) << 20) |
                 (((im >> 12) & 0xff) << 12) | 0x6f)
        elif op == "jr":
            w = I(0x67, 0, 0, r(a[0]), 0)
        elif op == "amoadd.d":   # amoadd.d rd, rs2, (rs1)
            w = R(0x2f, 3, 0, r(a[0]), r(a[2].strip("()")), r(a[1]))
        else:
            raise ValueError(f"unknown instruction: {ln}")
        out.append(w)
        pc += 4
    return out


STUB = """
    addi t0, zero, 1
    slli t0, t0, 31
    jr t0
"""

WORKLOAD = """
start:
    auipc s0, 0            # s0 = 0x80000000
    slli t0, a0, 10
    addi s1, s0, 1024      # s1 = 0x80003400 + 1 KiB * hartid
    add s1, s1, t0
    addi t1, zero, 3
    slli t1, t1, 12
    add s1, s1, t1
    add s2, s0, t1         # s2 = shared counter at 0x80003000
    addi s3, zero, 1
    slli s3, s3, 28
    slli t0, a0, 3
    add s3, s3, t0
    addi s3, s3, 256       # s3 = MMIO 0x10000100 + 8 * hartid
    addi s4, a0, 1         # xorshift state
    addi s5, zero, 0       # running sum
outer:
    addi t3, s1, 0
    addi t4, s1, 1024
inner:
    slli t0, s4, 13
    xor s4, s4, t0
    srli t0, s4, 7
    xor s4, s4, t0
    slli t0, s4, 17
    xor s4, s4, t0
    ld t1, 0(t3)
    srli t2, s4, 3
    add t2, t2, s4
    add t1, t1, t2
    sd t1, 0(t3)
    add s5, s5, t1
    addi t3, t3, 8
    bne t3, t4, inner
    addi t0, zero, 1
    amoadd.d t1, t0, (s2)
    add s5, s5, t1
    sd s5, 0(s3)
    j outer
"""


def words64(ws):
    ws = ws + [0x13] * (len(ws) % 2)          # pad with nop
    return [ws[i] | (ws[i + 1] << 32) for i in range(0, len(ws), 2)]


def harness():
    prog = words64(assemble(WORKLOAD))
    stub = words64(assemble(STUB))
    init = "\n".join(f"    mem[{i}] = 64'h{w:016x};" for i, w in enumerate(prog))
    stubc = "\n".join(f"      3'd{i}: mmio_word = 64'h{w:016x};" for i, w in enumerate(stub))
    return f"""// Generated by tools/gen_rocket.py: synthesizable harness for pre-generated Rocket
// Chip (ExampleRocketSystem): AXI4 memory with the workload, MMIO boot stub and sink.

// AXI4 memory, 64-bit data, one read and one write burst in flight (INCR bursts).
module rocket_axi_mem #(parameter AW = 13, parameter LAT = 8) (
  input             clock, reset,
  output            aw_ready, input aw_valid, input [3:0] aw_id, input [31:0] aw_addr,
  input  [7:0]      aw_len,
  output            w_ready,  input w_valid,  input [63:0] w_data, input [7:0] w_strb, input w_last,
  input             b_ready,  output reg b_valid, output reg [3:0] b_id,
  output            ar_ready, input ar_valid, input [3:0] ar_id, input [31:0] ar_addr,
  input  [7:0]      ar_len,
  input             r_ready,  output r_valid, output [3:0] r_id, output [63:0] r_data, output r_last
);
  reg [63:0] mem [0:(1 << AW) - 1];
  integer i;
  initial begin
    for (i = 0; i < (1 << AW); i = i + 1) mem[i] = 64'd0;
{init}
  end
  // read: accept, wait LAT cycles, then stream len+1 beats
  reg rbusy; reg [3:0] rid; reg [AW-1:0] raddr; reg [7:0] rleft; reg [7:0] rwait;
  assign ar_ready = !rbusy;
  assign r_valid = rbusy && rwait == 0;
  assign r_id = rid;
  assign r_data = mem[raddr];
  assign r_last = rleft == 0;
  always @(posedge clock)
    if (reset) begin rbusy <= 1'b0; rwait <= 8'd0; rleft <= 8'd0; rid <= 4'd0; raddr <= {{AW{{1'b0}}}}; end
    else if (!rbusy) begin
      if (ar_valid) begin rbusy <= 1'b1; rid <= ar_id; raddr <= ar_addr[AW+2:3]; rleft <= ar_len; rwait <= LAT; end
    end else if (rwait != 0) rwait <= rwait - 8'd1;
    else if (r_ready) begin
      raddr <= raddr + 1'b1;
      if (rleft == 0) rbusy <= 1'b0; else rleft <= rleft - 8'd1;
    end
  // write: accept the address, then the beats, then the response
  reg wbusy; reg [AW-1:0] waddr;
  assign aw_ready = !wbusy && !b_valid;
  assign w_ready = wbusy;
  always @(posedge clock)
    if (reset) begin wbusy <= 1'b0; b_valid <= 1'b0; b_id <= 4'd0; waddr <= {{AW{{1'b0}}}}; end
    else begin
      if (!wbusy && !b_valid && aw_valid) begin wbusy <= 1'b1; b_id <= aw_id; waddr <= aw_addr[AW+2:3]; end
      if (wbusy && w_valid) begin
        waddr <= waddr + 1'b1;
        if (w_last) begin wbusy <= 1'b0; b_valid <= 1'b1; end
      end
      if (b_valid && b_ready) b_valid <= 1'b0;
    end
  always @(posedge clock)
    if (!reset && wbusy && w_valid)
      for (i = 0; i < 8; i = i + 1)
        if (w_strb[i]) mem[waddr][8*i +: 8] <= w_data[8*i +: 8];
endmodule

// MMIO port: reads return the boot stub, writes are accepted (and visible to the caller).
module rocket_axi_mmio (
  input             clock, reset,
  output            aw_ready, input aw_valid, input [3:0] aw_id,
  output            w_ready,  input w_valid,  input w_last,
  input             b_ready,  output reg b_valid, output reg [3:0] b_id,
  output            ar_ready, input ar_valid, input [3:0] ar_id, input [30:0] ar_addr, input [7:0] ar_len,
  input             r_ready,  output r_valid, output [3:0] r_id, output [63:0] r_data, output r_last
);
  reg rbusy; reg [3:0] rid; reg [2:0] rw; reg [7:0] rleft;
  reg [63:0] mmio_word;
  always @(*)
    case (rw)
{stubc}
      default: mmio_word = 64'h0000001300000013;
    endcase
  assign ar_ready = !rbusy;
  assign r_valid = rbusy;
  assign r_id = rid;
  assign r_data = mmio_word;
  assign r_last = rleft == 0;
  always @(posedge clock)
    if (reset) begin rbusy <= 1'b0; rid <= 4'd0; rw <= 3'd0; rleft <= 8'd0; end
    else if (!rbusy) begin
      if (ar_valid) begin rbusy <= 1'b1; rid <= ar_id; rw <= ar_addr[5:3]; rleft <= ar_len; end
    end else if (r_ready) begin
      rw <= rw + 3'd1;
      if (rleft == 0) rbusy <= 1'b0; else rleft <= rleft - 8'd1;
    end
  reg wbusy;
  assign aw_ready = !wbusy && !b_valid;
  assign w_ready = wbusy;
  always @(posedge clock)
    if (reset) begin wbusy <= 1'b0; b_valid <= 1'b0; b_id <= 4'd0; end
    else begin
      if (!wbusy && !b_valid && aw_valid) begin wbusy <= 1'b1; b_id <= aw_id; end
      if (wbusy && w_valid && w_last) begin wbusy <= 1'b0; b_valid <= 1'b1; end
      if (b_valid && b_ready) b_valid <= 1'b0;
    end
endmodule
"""


def top(name, ncores):
    hr = "\n".join(f"    .resetctrl_hartIsInReset_{i}(rst)," for i in range(ncores))
    axi = []
    for side in ("mem", "mmio"):
        p = f"{side}_axi4_0"
        for ch, sigs in (("aw", "valid ready bits_id bits_addr bits_len"), ("w", "valid ready bits_data bits_strb bits_last"),
                         ("b", "valid ready bits_id"), ("ar", "valid ready bits_id bits_addr bits_len"),
                         ("r", "valid ready bits_id bits_data bits_last")):
            for s in sigs.split():
                axi.append(f"    .{p}_{ch}_{s}({side}_{ch}_{s.replace('bits_', '')}),")
    axi = "\n".join(axi)
    return f"""// Generated by tools/gen_rocket.py: {ncores}-core Rocket Chip (LiteX config
// {CONFIGS[name][0]}, designs/third_party/rocket) with the harness of rocket_harness.v.
module {name} (
  input         clock,
  input         reset,
  output        mmio_wfire,
  output [30:0] mmio_waddr,
  output [63:0] mmio_wdata,
  output        mem_arfire,
  output [31:0] mem_araddr,
  output        mem_awfire,
  output [31:0] mem_awaddr
);
  // hold the SoC in reset for 32 cycles after the external reset (its synchronizers)
  reg [5:0] rcnt;
  always @(posedge clock) if (reset) rcnt <= 6'd0; else if (!rcnt[5]) rcnt <= rcnt + 6'd1;
  wire rst = reset | !rcnt[5];
  wire mem_aw_valid, mem_aw_ready, mem_w_valid, mem_w_ready, mem_w_last, mem_b_valid, mem_b_ready;
  wire mem_ar_valid, mem_ar_ready, mem_r_valid, mem_r_ready, mem_r_last;
  wire [3:0] mem_aw_id, mem_b_id, mem_ar_id, mem_r_id;
  wire [31:0] mem_aw_addr, mem_ar_addr;
  wire [7:0] mem_aw_len, mem_ar_len, mem_w_strb;
  wire [63:0] mem_w_data, mem_r_data;
  wire mmio_aw_valid, mmio_aw_ready, mmio_w_valid, mmio_w_ready, mmio_w_last, mmio_b_valid, mmio_b_ready;
  wire mmio_ar_valid, mmio_ar_ready, mmio_r_valid, mmio_r_ready, mmio_r_last;
  wire [3:0] mmio_aw_id, mmio_b_id, mmio_ar_id, mmio_r_id;
  wire [30:0] mmio_aw_addr, mmio_ar_addr;
  wire [7:0] mmio_aw_len, mmio_ar_len, mmio_w_strb;
  wire [63:0] mmio_w_data, mmio_r_data;
  wire dmactive;
  reg [30:0] mmio_awaddr_q;
  always @(posedge clock) if (mmio_aw_valid && mmio_aw_ready) mmio_awaddr_q <= mmio_aw_addr;
  assign mmio_wfire = mmio_w_valid && mmio_w_ready;
  assign mmio_waddr = mmio_awaddr_q;
  assign mmio_wdata = mmio_w_data;
  assign mem_arfire = mem_ar_valid && mem_ar_ready;
  assign mem_araddr = mem_ar_addr;
  assign mem_awfire = mem_aw_valid && mem_aw_ready;
  assign mem_awaddr = mem_aw_addr;
  ExampleRocketSystem soc (
    .clock(clock), .reset(rst),
{hr}
    .debug_clock(clock), .debug_reset(rst),
    .debug_clockeddmi_dmi_req_valid(1'b0), .debug_clockeddmi_dmi_req_bits_addr(7'd0),
    .debug_clockeddmi_dmi_req_bits_data(32'd0), .debug_clockeddmi_dmi_req_bits_op(2'd0),
    .debug_clockeddmi_dmi_resp_ready(1'b1), .debug_clockeddmi_dmiClock(clock),
    .debug_clockeddmi_dmiReset(rst), .debug_dmactive(dmactive), .debug_dmactiveAck(dmactive),
{axi}
    .mem_axi4_0_r_bits_resp(2'd0), .mem_axi4_0_b_bits_resp(2'd0),
    .mmio_axi4_0_r_bits_resp(2'd0), .mmio_axi4_0_b_bits_resp(2'd0),
    .l2_frontend_bus_axi4_0_aw_valid(1'b0), .l2_frontend_bus_axi4_0_aw_bits_id(8'd0),
    .l2_frontend_bus_axi4_0_aw_bits_addr(32'd0), .l2_frontend_bus_axi4_0_aw_bits_len(8'd0),
    .l2_frontend_bus_axi4_0_aw_bits_size(3'd0), .l2_frontend_bus_axi4_0_aw_bits_burst(2'd0),
    .l2_frontend_bus_axi4_0_aw_bits_lock(1'b0), .l2_frontend_bus_axi4_0_aw_bits_cache(4'd0),
    .l2_frontend_bus_axi4_0_aw_bits_prot(3'd0), .l2_frontend_bus_axi4_0_aw_bits_qos(4'd0),
    .l2_frontend_bus_axi4_0_w_valid(1'b0), .l2_frontend_bus_axi4_0_w_bits_data(64'd0),
    .l2_frontend_bus_axi4_0_w_bits_strb(8'd0), .l2_frontend_bus_axi4_0_w_bits_last(1'b0),
    .l2_frontend_bus_axi4_0_b_ready(1'b1),
    .l2_frontend_bus_axi4_0_ar_valid(1'b0), .l2_frontend_bus_axi4_0_ar_bits_id(8'd0),
    .l2_frontend_bus_axi4_0_ar_bits_addr(32'd0), .l2_frontend_bus_axi4_0_ar_bits_len(8'd0),
    .l2_frontend_bus_axi4_0_ar_bits_size(3'd0), .l2_frontend_bus_axi4_0_ar_bits_burst(2'd0),
    .l2_frontend_bus_axi4_0_ar_bits_lock(1'b0), .l2_frontend_bus_axi4_0_ar_bits_cache(4'd0),
    .l2_frontend_bus_axi4_0_ar_bits_prot(3'd0), .l2_frontend_bus_axi4_0_ar_bits_qos(4'd0),
    .l2_frontend_bus_axi4_0_r_ready(1'b1),
    .interrupts(8'd0)
  );
  rocket_axi_mem mem (
    .clock(clock), .reset(rst),
    .aw_ready(mem_aw_ready), .aw_valid(mem_aw_valid), .aw_id(mem_aw_id), .aw_addr(mem_aw_addr), .aw_len(mem_aw_len),
    .w_ready(mem_w_ready), .w_valid(mem_w_valid), .w_data(mem_w_data), .w_strb(mem_w_strb), .w_last(mem_w_last),
    .b_ready(mem_b_ready), .b_valid(mem_b_valid), .b_id(mem_b_id),
    .ar_ready(mem_ar_ready), .ar_valid(mem_ar_valid), .ar_id(mem_ar_id), .ar_addr(mem_ar_addr), .ar_len(mem_ar_len),
    .r_ready(mem_r_ready), .r_valid(mem_r_valid), .r_id(mem_r_id), .r_data(mem_r_data), .r_last(mem_r_last)
  );
  rocket_axi_mmio mmio (
    .clock(clock), .reset(rst),
    .aw_ready(mmio_aw_ready), .aw_valid(mmio_aw_valid), .aw_id(mmio_aw_id),
    .w_ready(mmio_w_ready), .w_valid(mmio_w_valid), .w_last(mmio_w_last),
    .b_ready(mmio_b_ready), .b_valid(mmio_b_valid), .b_id(mmio_b_id),
    .ar_ready(mmio_ar_ready), .ar_valid(mmio_ar_valid), .ar_id(mmio_ar_id), .ar_addr(mmio_ar_addr), .ar_len(mmio_ar_len),
    .r_ready(mmio_r_ready), .r_valid(mmio_r_valid), .r_id(mmio_r_id), .r_data(mmio_r_data), .r_last(mmio_r_last)
  );
endmodule
"""


def main():
    open(os.path.join(RTL, "rocket_harness.v"), "w").write(harness())
    for name, (_, n) in CONFIGS.items():
        open(os.path.join(RTL, f"{name}.v"), "w").write(top(name, n))
    print("wrote designs/rtl/rocket_harness.v, " + ", ".join(f"designs/rtl/{n}.v" for n in CONFIGS))


if __name__ == "__main__":
    main()
